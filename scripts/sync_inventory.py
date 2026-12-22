#!/usr/bin/env python3
"""Keep the public request form and the Go High Level inventory in step.

Runs in GitHub Actions on a schedule. Each run:
  1. Reads every Resource Item record from Go High Level (Vital Signs).
  2. Reads every card on the Resource Requests pipeline.
  3. Takes stock out of inventory for cards in "Fulfilled" that have not been
     deducted yet, and marks those cards as deducted.
  4. Recalculates "Quantity Reserved" from cards still in progress.
  5. Adds stock for cards on the Partner Deliveries pipeline that staff moved
     to "Confirmed - Add to Stock", and marks those cards as added.
  6. Writes catalog.json (the list the public form shows) and items-all.json
     (the list the staff delivery-log page shows).
  7. Sends staff a notice when an item drops to its low-stock level or runs
     out, and a weekly summary on Mondays. Notices go to the Go High Level
     webhook in NOTICE_WEBHOOK_URL (a repository variable).

Needs the GHL_TOKEN environment variable: a Private Integration token from the
Vital Signs sub-account. It is read from GitHub Secrets and never stored here.
"""
import datetime
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://services.leadconnectorhq.com"
LOCATION_ID = "nUaIsosnzTDmS8kvVaof"
OBJECT_KEY = "custom_objects.resource_items"
PIPELINE_ID = "FDWtWrAFlTGrJXICmiNK"

# Pipeline stages
STAGE_FULFILLED = "0a0781af-c113-4763-aabc-790665a9b541"
STAGE_DENIED = "1af60350-ede7-4e1c-9ccc-13d99803a233"
# Any other stage (New, Under Review, Approved, Ready) holds stock in reserve.

# Opportunity custom fields
FIELD_ITEM_CODES = "4L9J9WAVJBs9mYQY6EgX"   # "HYG-001:2|BED-001:1"
FIELD_DEDUCTED = "avA6yiWKtY8tpMHLaFnc"     # filled in by this script

# Partner Deliveries pipeline
DELIVERY_PIPELINE_ID = "aJJbTHgE0lipGQRT9O0f"
STAGE_DELIVERY_CONFIRMED = "6e9a5fa7-72ea-492b-ba04-b6ed9b8e74ef"

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
CATALOG_PATH = os.path.join(ROOT, "catalog.json")
ITEMS_ALL_PATH = os.path.join(ROOT, "items-all.json")
STATE_PATH = os.path.join(ROOT, "sync-state.json")
NOTICE_URL = os.environ.get("NOTICE_WEBHOOK_URL", "").strip()
FORCE_WEEKLY = os.environ.get("FORCE_WEEKLY") == "1"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
TOKEN = os.environ.get("GHL_TOKEN", "").strip()


def api(method, path, query=None, body=None):
    url = BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN,
        "Version": "2021-07-28",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "resource-inventory-sync",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:500]
        raise RuntimeError("%s %s failed: %s %s" % (method, path, err.code, detail))


def num(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def fetch_items():
    items, page = [], 1
    while True:
        res = api("POST", "/objects/%s/records/search" % OBJECT_KEY,
                  body={"locationId": LOCATION_ID, "page": page, "pageLimit": 100, "query": ""})
        batch = res.get("records", [])
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def fetch_cards(pipeline_id):
    cards, page = [], 1
    names = {"pipelineId": pipeline_id, "locationId": LOCATION_ID}
    while True:
        query = dict(names, limit=100, page=page, status="all")
        try:
            res = api("GET", "/opportunities/search", query=query)
        except RuntimeError:
            if "pipelineId" not in names:
                raise
            # Older accounts expect snake_case names on this endpoint.
            names = {"pipeline_id": pipeline_id, "location_id": LOCATION_ID}
            continue
        batch = res.get("opportunities", [])
        cards.extend(batch)
        if len(batch) < 100:
            return cards
        page += 1


def field(card, field_id):
    for cf in card.get("customFields") or []:
        if cf.get("id") == field_id:
            for key in ("fieldValueString", "fieldValueLargeText", "fieldValue", "value"):
                if cf.get(key) not in (None, ""):
                    return str(cf[key])
    return ""


def parse_codes(text):
    """'HYG-001:2|BED-001:1' -> {'HYG-001': 2, 'BED-001': 1}"""
    out = {}
    for part in text.replace("\n", "|").replace(",", "|").split("|"):
        if ":" not in part:
            continue
        code, _, qty = part.rpartition(":")
        code, qty = code.strip().upper(), num(qty.strip())
        if code and qty > 0:
            out[code] = out.get(code, 0) + qty
    return out


def option_labels():
    """Map option keys to the labels staff see, e.g. food_pantry -> Food & Pantry."""
    labels = {}
    try:
        res = api("GET", "/custom-fields/object-key/" + OBJECT_KEY, query={"locationId": LOCATION_ID})
        for f in res.get("fields", []):
            short = f.get("fieldKey", "").rsplit(".", 1)[-1]
            labels[short] = {o.get("key"): o.get("label") for o in f.get("options") or []}
    except RuntimeError as err:
        print("Note: could not read option labels (%s). Using the stored keys." % err)
    return labels


def pretty(key):
    return str(key or "").replace("_", " ").title()


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def parse_time(text):
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def within_days(text, days):
    when = parse_time(text)
    return bool(when) and (now() - when) <= datetime.timedelta(days=days)


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path) as fh:
                return json.load(fh)
        except ValueError:
            pass
    return default


def save_json(path, doc):
    if DRY_RUN:
        return
    with open(path, "w") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def send_notice(kind, summary, details, short, closing):
    """Post a staff notice to the Go High Level webhook. Returns True if sent."""
    if not NOTICE_URL:
        print("Notice not sent (NOTICE_WEBHOOK_URL is not set): " + summary)
        return False
    if DRY_RUN:
        print("DRY RUN, notice not sent: " + summary)
        return False
    body = {"kind": kind, "summary": summary, "details": details, "short": short[:230],
            "closing": closing, "generated_at": now().strftime("%Y-%m-%d %H:%M UTC")}
    req = urllib.request.Request(NOTICE_URL, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "resource-inventory-sync"})
    try:
        with urllib.request.urlopen(req, timeout=60):
            print("Notice sent: " + summary)
            return True
    except Exception as err:  # never print the URL
        print("Notice failed (%s): %s" % (type(err).__name__, summary))
        return False


def stock_state(available, level):
    if available <= 0:
        return "out"
    if level > 0 and available <= level:
        return "low"
    return "ok"


RANK = {"ok": 0, "low": 1, "out": 2}


def main():
    if not TOKEN:
        print("GHL_TOKEN is not set. Add it under the repository's Settings > Secrets and variables > Actions. Skipping this run.")
        return 0

    items = fetch_items()
    cards = fetch_cards(PIPELINE_ID)
    deliveries = fetch_cards(DELIVERY_PIPELINE_ID)
    labels = option_labels()
    state = load_json(STATE_PATH, {})
    print("Read %d inventory items, %d request cards and %d delivery cards."
          % (len(items), len(cards), len(deliveries)))

    by_code = {}
    for it in items:
        code = str(it.get("properties", {}).get("item_code") or "").strip().upper()
        if code:
            by_code[code] = it

    on_hand = {c: num(it["properties"].get("quantity_on_hand")) for c, it in by_code.items()}
    distributed = {c: num(it["properties"].get("total_distributed")) for c, it in by_code.items()}
    received = {c: num(it["properties"].get("total_received")) for c, it in by_code.items()}
    reserved = {c: 0 for c in by_code}
    got_delivery = set()
    problems = []
    today = now().strftime("%Y-%m-%d")

    # Partner deliveries that staff confirmed: add to stock once per card.
    for card in deliveries:
        if card.get("pipelineStageId") != STAGE_DELIVERY_CONFIRMED or field(card, FIELD_DEDUCTED):
            continue
        arrived = parse_codes(field(card, FIELD_ITEM_CODES))
        if not arrived:
            continue
        print("Adding stock for %s: %s" % (card.get("name"), arrived))
        if not DRY_RUN:
            api("PUT", "/opportunities/" + card["id"],
                body={"customFields": [{"id": FIELD_DEDUCTED,
                                        "field_value": "Added to stock " + now().strftime("%Y-%m-%d %H:%M UTC")}]})
        for code, qty in arrived.items():
            if code not in by_code:
                problems.append("%s: item code %s is not in inventory, add it by hand" % (card.get("name"), code))
                continue
            on_hand[code] += qty
            received[code] += qty
            got_delivery.add(code)

    for card in cards:
        wanted = parse_codes(field(card, FIELD_ITEM_CODES))
        if not wanted:
            continue
        stage = card.get("pipelineStageId")
        if stage == STAGE_DENIED or card.get("status") in ("lost", "abandoned"):
            continue
        if stage == STAGE_FULFILLED or card.get("status") == "won":
            if field(card, FIELD_DEDUCTED):
                continue
            stamp = "Deducted " + now().strftime("%Y-%m-%d %H:%M UTC")
            print("Deducting stock for %s: %s" % (card.get("name"), wanted))
            if not DRY_RUN:
                # Mark the card first so a failure cannot deduct the same card twice.
                api("PUT", "/opportunities/" + card["id"],
                    body={"customFields": [{"id": FIELD_DEDUCTED, "field_value": stamp}]})
            for code, qty in wanted.items():
                if code not in by_code:
                    problems.append("%s: item code %s is not in inventory" % (card.get("name"), code))
                    continue
                on_hand[code] = max(0, on_hand[code] - qty)
                distributed[code] += qty
        else:
            for code, qty in wanted.items():
                if code in reserved:
                    reserved[code] += qty
                else:
                    problems.append("%s: item code %s is not in inventory" % (card.get("name"), code))

    for code, it in by_code.items():
        props = it["properties"]
        change = {}
        if num(props.get("quantity_on_hand")) != on_hand[code]:
            change["quantity_on_hand"] = on_hand[code]
        if num(props.get("total_distributed")) != distributed[code]:
            change["total_distributed"] = distributed[code]
        if num(props.get("quantity_reserved")) != reserved[code] or props.get("quantity_reserved") is None:
            change["quantity_reserved"] = reserved[code]
        if num(props.get("total_received")) != received[code]:
            change["total_received"] = received[code]
        if change:
            print("Updating %s: %s" % (code, change))
            if not DRY_RUN:
                path = "/objects/%s/records/%s" % (OBJECT_KEY, it["id"])
                api("PUT", path, query={"locationId": LOCATION_ID}, body={"properties": change})
                if code in got_delivery:
                    try:  # the date is a nice-to-have; never let it block the stock numbers
                        api("PUT", path, query={"locationId": LOCATION_ID},
                            body={"properties": {"last_received_date": today}})
                    except RuntimeError as err:
                        print("Note: could not set Last Received Date for %s (%s)" % (code, err))

    catalog = []
    for code, it in sorted(by_code.items()):
        props = it["properties"]
        if props.get("listing_status") != "active":
            continue
        entry = {
            "code": code,
            "name": str(props.get("item_name") or code),
            "category": labels.get("category", {}).get(props.get("category")) or pretty(props.get("category")) or "Other",
            "description": str(props.get("public_description") or ""),
            "unit": labels.get("unit", {}).get(props.get("unit")) or pretty(props.get("unit")),
            "available": max(0, on_hand[code] - reserved[code]),
            "max": num(props.get("max_per_request")),
        }
        catalog.append(entry)

    old = load_json(CATALOG_PATH, {})
    if old.get("items") != catalog:
        save_json(CATALOG_PATH, {"updated_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"), "items": catalog})
        print("catalog.json updated: %d items listed." % len(catalog))
    else:
        print("catalog.json already current: %d items listed." % len(catalog))

    # Every item that is not discontinued, without quantities, for the staff delivery-log page.
    everything = []
    for code, it in sorted(by_code.items()):
        props = it["properties"]
        if props.get("listing_status") == "discontinued":
            continue
        everything.append({
            "code": code,
            "name": str(props.get("item_name") or code),
            "category": labels.get("category", {}).get(props.get("category")) or pretty(props.get("category")) or "Other",
            "unit": labels.get("unit", {}).get(props.get("unit")) or pretty(props.get("unit")),
        })
    if load_json(ITEMS_ALL_PATH, {}).get("items") != everything:
        save_json(ITEMS_ALL_PATH, {"updated_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"), "items": everything})
        print("items-all.json updated: %d items." % len(everything))

    # Low-stock alerts: one notice when an item gets worse (ok -> low -> out).
    def name_of(code):
        return str(by_code[code]["properties"].get("item_name") or code)

    before = state.get("alerts", {})
    current, worse = {}, []
    for code, it in sorted(by_code.items()):
        props = it["properties"]
        if props.get("listing_status") != "active":
            continue
        left = on_hand[code] - reserved[code]
        level = num(props.get("low_stock_level"))
        st = stock_state(left, level)
        if st != "ok":
            current[code] = st
        if RANK[st] > RANK.get(before.get(code, "ok"), 0):
            worse.append((code, st, left, level))

    def line(code, st, left, level):
        if st == "out":
            return "OUT OF STOCK: %s [%s] - %d left" % (name_of(code), code, max(0, left))
        return "LOW: %s [%s] - %d left (alert level %d)" % (name_of(code), code, left, level)

    alerts_saved = True
    if worse:
        outs = sum(1 for w in worse if w[1] == "out")
        lows = len(worse) - outs
        parts = []
        if outs:
            parts.append("%d out of stock" % outs)
        if lows:
            parts.append("%d running low" % lows)
        alerts_saved = send_notice(
            "low_stock",
            "Stock alert: " + " and ".join(parts),
            "\n".join(line(*w) for w in worse),
            "; ".join("%s %s (%d left)" % (w[1].upper(), name_of(w[0]), max(0, w[2])) for w in worse),
            "\"Left\" means quantity on hand minus what is already promised on open requests. "
            "Out-of-stock items are hidden from the public request form until stock is added. "
            "To update stock, open Resource Items in the CRM and raise Quantity On Hand, "
            "or log a delivery on the delivery-log page.")
    if alerts_saved:
        state["alerts"] = current  # if a notice failed, keep the old state so it is retried

    # Weekly summary: Mondays after 8 AM Eastern (13:00 UTC), once per week.
    week = now().strftime("%G-W%V")
    due = now().weekday() == 0 and now().hour >= 13 and state.get("last_weekly") != week
    if due or FORCE_WEEKLY:
        new = [c for c in cards if within_days(c.get("createdAt"), 7)]
        filled = [c for c in cards if c.get("pipelineStageId") == STAGE_FULFILLED
                  and within_days(c.get("lastStageChangeAt"), 7)]
        denied = [c for c in cards if c.get("pipelineStageId") == STAGE_DENIED
                  and within_days(c.get("lastStageChangeAt"), 7)]
        open_now = [c for c in cards if c.get("pipelineStageId") not in (STAGE_FULFILLED, STAGE_DENIED)
                    and c.get("status") == "open"]
        confirmed = [c for c in deliveries if c.get("pipelineStageId") == STAGE_DELIVERY_CONFIRMED
                     and within_days(c.get("lastStageChangeAt"), 7)]
        waiting = [c for c in deliveries if c.get("pipelineStageId") not in
                   (STAGE_DELIVERY_CONFIRMED, "f24bbeb0-5444-4f1b-b75c-6b426a30afa7")]

        def units(group):
            return sum(sum(parse_codes(field(c, FIELD_ITEM_CODES)).values()) for c in group)

        asked = {}
        for c in new:
            for code, qty in parse_codes(field(c, FIELD_ITEM_CODES)).items():
                asked[code] = asked.get(code, 0) + qty
        top = sorted(asked.items(), key=lambda kv: -kv[1])[:5]
        active = [c for c, it in by_code.items() if it["properties"].get("listing_status") == "active"]
        text = [
            "REQUESTS, LAST 7 DAYS",
            "New requests: %d (%d units asked for)" % (len(new), units(new)),
            "Fulfilled: %d (%d units given out)" % (len(filled), units(filled)),
            "Denied or cancelled: %d" % len(denied),
            "Still open right now: %d" % len(open_now),
            "",
            "DELIVERIES, LAST 7 DAYS",
            "Confirmed deliveries: %d (%d units added)" % (len(confirmed), units(confirmed)),
            "Logged and waiting for review: %d" % len(waiting),
            "",
            "INVENTORY RIGHT NOW",
            "Active items: %d, with %d units on hand" % (len(active), sum(on_hand[c] for c in active)),
        ]
        if top:
            text += ["", "MOST REQUESTED THIS WEEK"]
            text += ["%d x %s [%s]" % (qty, name_of(code) if code in by_code else code, code) for code, qty in top]
        if current:
            text += ["", "NEEDS RESTOCKING"]
            text += [line(c, st, on_hand[c] - reserved[c], num(by_code[c]["properties"].get("low_stock_level")))
                     for c, st in sorted(current.items(), key=lambda kv: -RANK[kv[1]])]
        else:
            text += ["", "Nothing is low or out of stock."]
        if send_notice(
                "weekly_summary",
                "Weekly summary: %d new requests, %d fulfilled, %d deliveries" % (len(new), len(filled), len(confirmed)),
                "\n".join(text),
                "%d new, %d fulfilled, %d deliveries, %d items need restocking"
                % (len(new), len(filled), len(confirmed), len(current)),
                "Open the Resource Requests and Partner Deliveries pipelines in the CRM for the details."):
            state["last_weekly"] = week

    if load_json(STATE_PATH, {}) != state:
        save_json(STATE_PATH, state)

    if current:
        print("Needs restocking: " + ", ".join("%s (%s)" % kv for kv in sorted(current.items())))
    for p in problems:
        print("Check: " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
