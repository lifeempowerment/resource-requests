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
  7. Applies stock counts that staff confirmed on the Stock Counts pipeline:
     Quantity On Hand is set to the counted number, once per card.
  8. Writes inventory.json, the full picture the staff dashboard (admin.html)
     shows.
  9. Sends staff a notice when an item drops to its low-stock level or runs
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
FIELD_REQUESTING_FOR = "U0BFN6pfjFkBMOFAcacN"
FIELD_PICKUP_OR_DELIVERY = "h8iUqmlnAzS09S8bnUdV"

# Partner Deliveries pipeline
DELIVERY_PIPELINE_ID = "aJJbTHgE0lipGQRT9O0f"
STAGE_DELIVERY_CONFIRMED = "6e9a5fa7-72ea-492b-ba04-b6ed9b8e74ef"

# Stock Counts pipeline
COUNT_PIPELINE_ID = "FlBDGuBURhE6YJrzUEj6"
STAGE_COUNT_CONFIRMED = "fdb0d172-e657-49f9-8330-cfbac975ab82"
STAGE_COUNT_REJECTED = "146b20c7-3476-4eb8-b18b-6c9c0fca5fa6"
STAGE_DELIVERY_REJECTED = "f24bbeb0-5444-4f1b-b75c-6b426a30afa7"
# Resource Partners pipeline (partner and church registrations, bulk requests)
PARTNER_PIPELINE_ID = "jaNYXDEbYpAv4gEvCv50"
STAGE_PARTNER_APPROVED = "4cb176ca-ab27-45cc-bc68-7a5e50a0234d"
STAGE_PARTNER_DECLINED = "f68a23ef-bbaa-4fa1-9c47-cc2ba82b7647"
STAGE_NAMES = {
    "83676c74-766b-4a13-86a5-6b047df38333": "New Request",
    "d9e62763-a4cc-4a48-a962-7934833d03a9": "Under Review",
    "4ead48f7-f213-4df0-9a9a-eb43aad7f78a": "Approved",
    "9751c9da-c2a5-487e-9e49-a46edbc1fb08": "Ready for Pickup / Delivery",
}

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
CATALOG_PATH = os.path.join(ROOT, "catalog.json")
ITEMS_ALL_PATH = os.path.join(ROOT, "items-all.json")
STATE_PATH = os.path.join(ROOT, "sync-state.json")
INVENTORY_PATH = os.path.join(ROOT, "inventory.json")
NOTICE_URL = os.environ.get("NOTICE_WEBHOOK_URL", "").strip()
FORCE_WEEKLY = os.environ.get("FORCE_WEEKLY") == "1"
FORCE_REMINDER = os.environ.get("FORCE_REMINDER") == "1"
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


def parse_counts(text):
    """Like parse_codes, but a count of 0 is kept: 'HYG-001:0' means none on the shelf."""
    out = {}
    for part in text.replace("\n", "|").replace(",", "|").split("|"):
        if ":" not in part:
            continue
        code, _, qty = part.rpartition(":")
        code, qty = code.strip().upper(), qty.strip()
        try:
            qty = int(float(qty))
        except ValueError:
            continue
        if code and qty >= 0:
            out[code] = qty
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


def days_since(text):
    when = parse_time(text)
    return (now() - when).days if when else 0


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
    try:
        counts = fetch_cards(COUNT_PIPELINE_ID)
    except RuntimeError as err:  # never let the count board block requests and deliveries
        print("Note: could not read the Stock Counts pipeline (%s)" % err)
        counts = []
    try:
        partners = fetch_cards(PARTNER_PIPELINE_ID)
    except RuntimeError as err:  # never let the partner board block requests and deliveries
        print("Note: could not read the Resource Partners pipeline (%s)" % err)
        partners = []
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
    got_count = set()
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

    # Stock counts that staff confirmed: set Quantity On Hand to the counted
    # number, once per card. Runs after deliveries and fulfilled requests, so
    # the count is the final word. Oldest card first, so the newest count wins.
    for card in sorted(counts, key=lambda c: str(c.get("createdAt") or "")):
        if card.get("pipelineStageId") != STAGE_COUNT_CONFIRMED or field(card, FIELD_DEDUCTED):
            continue
        counted = parse_counts(field(card, FIELD_ITEM_CODES))
        if not counted:
            continue
        print("Applying stock count %s: %s" % (card.get("name"), counted))
        if not DRY_RUN:
            api("PUT", "/opportunities/" + card["id"],
                body={"customFields": [{"id": FIELD_DEDUCTED,
                                        "field_value": "Count applied " + now().strftime("%Y-%m-%d %H:%M UTC")}]})
        for code, qty in counted.items():
            if code not in by_code:
                problems.append("%s: item code %s is not in inventory" % (card.get("name"), code))
                continue
            if on_hand[code] != qty:
                print("  %s: %d -> %d" % (code, on_hand[code], qty))
            on_hand[code] = qty
            got_count.add(code)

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
        if code in got_count and not DRY_RUN:
            try:
                api("PUT", "/objects/%s/records/%s" % (OBJECT_KEY, it["id"]), query={"locationId": LOCATION_ID},
                    body={"properties": {"last_counted_date": today}})
            except RuntimeError as err:
                print("Note: could not set Last Counted Date for %s (%s)" % (code, err))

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
            "PARTNERS AND CHURCHES",
            "New partner forms, last 7 days: %d" % len([c for c in partners if within_days(c.get("createdAt"), 7)]),
            "Waiting for review: %d" % len([c for c in partners if c.get("status") == "open" and c.get(
                "pipelineStageId") not in (STAGE_PARTNER_APPROVED, STAGE_PARTNER_DECLINED)]),
            "Approved partners in total: %d" % len([c for c in partners if c.get("pipelineStageId") == STAGE_PARTNER_APPROVED]),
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

    # Daily reminder: weekdays after 8 AM Eastern (13:00 UTC), once per day, and only
    # when something has been sitting too long. Nobody should wait on a forgotten card.
    def number(c):
        return str(c.get("name") or "").split(" - ")[0][:40]

    overdue = []
    for c in cards:
        stage = STAGE_NAMES.get(c.get("pipelineStageId"))
        if not stage or c.get("status") != "open":
            continue
        days = days_since(c.get("lastStageChangeAt") or c.get("createdAt"))
        limit = 2 if stage in ("New Request", "Under Review") else 5
        if days >= limit:
            overdue.append((days, "Request %s: %d days in %s" % (number(c), days, stage)))
    for group, done, what in ((partners, (STAGE_PARTNER_APPROVED, STAGE_PARTNER_DECLINED), "Partner form"),
                              (deliveries, (STAGE_DELIVERY_CONFIRMED, STAGE_DELIVERY_REJECTED), "Delivery"),
                              (counts, (STAGE_COUNT_CONFIRMED, STAGE_COUNT_REJECTED), "Stock count")):
        for c in group:
            if c.get("status") != "open" or c.get("pipelineStageId") in done:
                continue
            days = days_since(c.get("lastStageChangeAt") or c.get("createdAt"))
            if days >= 3:
                overdue.append((days, "%s %s: waiting %d days for review" % (what, number(c), days)))
    overdue.sort(key=lambda r: -r[0])
    day = now().strftime("%Y-%m-%d")
    remind = now().weekday() < 5 and now().hour >= 13 and state.get("last_reminder") != day
    if overdue and (remind or FORCE_REMINDER):
        if send_notice(
                "waiting_reminder",
                "Reminder: %d item%s waiting on the team" % (len(overdue), "" if len(overdue) == 1 else "s"),
                "\n".join(r[1] for r in overdue[:40]),
                "%d waiting on the team. Oldest: %s" % (len(overdue), overdue[0][1]),
                "Requests are flagged after 2 days in New Request or Under Review, and after 5 days in "
                "Approved or Ready. Partner forms, deliveries and stock counts are flagged after 3 days. "
                "Open the pipelines in the CRM and move each card to its next stage. "
                "This reminder is sent once a day on weekdays, only while something is waiting."):
            state["last_reminder"] = day
    stale_requests = len([r for r in overdue if r[1].startswith("Request ")])

    # Where stock came from and where it went, for the master dashboard (master.html).
    # Totals, item names and card numbers only. No people's names: this file is public.
    def cat_of(code):
        if code not in by_code:
            return "Other"
        props = by_code[code]["properties"]
        return labels.get("category", {}).get(props.get("category")) or pretty(props.get("category")) or "Other"

    def describe(lines_):
        return ", ".join("%d x %s" % (q, name_of(c) if c in by_code else c) for c, q in sorted(lines_.items()))[:300]

    months = []
    y, mth = now().year, now().month
    for _ in range(12):
        months.append("%04d-%02d" % (y, mth))
        mth -= 1
        if mth == 0:
            y, mth = y - 1, 12
    months.reverse()
    monthly = {k: {"month": k, "units_in": 0, "units_out": 0, "requests_new": 0,
                   "requests_fulfilled": 0, "deliveries": 0} for k in months}
    item_flow = {c: {"out_30": 0, "in_30": 0, "out_90": 0} for c in by_code}
    cat_out, purpose_out, method_out, top_out = {}, {}, {}, {}
    recent = []
    for c in cards:
        made = str(c.get("createdAt") or "")[:7]
        if made in monthly:
            monthly[made]["requests_new"] += 1
        if not (c.get("pipelineStageId") == STAGE_FULFILLED or c.get("status") == "won"):
            continue
        when = str(c.get("lastStageChangeAt") or c.get("createdAt") or "")
        lines_ = parse_codes(field(c, FIELD_ITEM_CODES))
        units_ = sum(lines_.values())
        if when[:7] in monthly:
            monthly[when[:7]]["requests_fulfilled"] += 1
            monthly[when[:7]]["units_out"] += units_
        in_30, in_90 = within_days(when, 30), within_days(when, 90)
        for code, qty in lines_.items():
            if code in item_flow:
                if in_30:
                    item_flow[code]["out_30"] += qty
                if in_90:
                    item_flow[code]["out_90"] += qty
            if in_90:
                cat_out[cat_of(code)] = cat_out.get(cat_of(code), 0) + qty
                top_out[code] = top_out.get(code, 0) + qty
        if in_90:
            for bucket, fid in ((purpose_out, FIELD_REQUESTING_FOR), (method_out, FIELD_PICKUP_OR_DELIVERY)):
                key = (field(c, fid).strip() or "Not stated")[:40]
                bucket[key] = bucket.get(key, 0) + units_
        recent.append({"date": when[:10], "kind": "out", "ref": number(c), "units": units_, "items": describe(lines_)})
    for c in deliveries:
        if c.get("pipelineStageId") != STAGE_DELIVERY_CONFIRMED:
            continue
        when = str(c.get("lastStageChangeAt") or c.get("createdAt") or "")
        lines_ = parse_codes(field(c, FIELD_ITEM_CODES))
        units_ = sum(lines_.values())
        if when[:7] in monthly:
            monthly[when[:7]]["deliveries"] += 1
            monthly[when[:7]]["units_in"] += units_
        if within_days(when, 30):
            for code, qty in lines_.items():
                if code in item_flow:
                    item_flow[code]["in_30"] += qty
        recent.append({"date": when[:10], "kind": "in", "ref": number(c), "units": units_, "items": describe(lines_)})
    for c in counts:
        if c.get("pipelineStageId") != STAGE_COUNT_CONFIRMED:
            continue
        when = str(c.get("lastStageChangeAt") or c.get("createdAt") or "")
        lines_ = parse_counts(field(c, FIELD_ITEM_CODES))
        recent.append({"date": when[:10], "kind": "count", "ref": number(c), "units": len(lines_),
                       "items": ", ".join("%s set to %d" % (name_of(k) if k in by_code else k, v)
                                          for k, v in sorted(lines_.items()))[:300]})
    recent.sort(key=lambda r: r["date"], reverse=True)

    def ranked(bucket, limit=8):
        return [{"name": k, "units": v} for k, v in sorted(bucket.items(), key=lambda kv: -kv[1])[:limit] if v > 0]

    def stage_counts(group, names, other=None):
        """Count cards per stage. A stage not named here counts under `other` (the waiting stage)."""
        out = {}
        if other:
            out[other] = 0
        for label_ in names.values():
            out[label_] = 0
        for c in group:
            label_ = names.get(c.get("pipelineStageId"), other)
            if label_:
                out[label_] += 1
        return out

    flow = {
        "months": [monthly[k] for k in months],
        "out_by_category_90d": ranked(cat_out),
        "out_by_purpose_90d": ranked(purpose_out),
        "out_by_method_90d": ranked(method_out),
        "top_items_90d": [{"code": k, "name": name_of(k) if k in by_code else k, "units": v}
                          for k, v in sorted(top_out.items(), key=lambda kv: -kv[1])[:8]],
        "recent": recent[:60],
        "boards": {
            "Resource Requests": stage_counts(cards, dict(STAGE_NAMES, **{
                STAGE_FULFILLED: "Fulfilled", STAGE_DENIED: "Denied / Cancelled"})),
            "Partner Deliveries": stage_counts(deliveries, {
                STAGE_DELIVERY_CONFIRMED: "Confirmed", STAGE_DELIVERY_REJECTED: "Rejected"}, "Waiting for review"),
            "Stock Counts": stage_counts(counts, {
                STAGE_COUNT_CONFIRMED: "Confirmed", STAGE_COUNT_REJECTED: "Rejected"}, "Waiting for review"),
            "Resource Partners": stage_counts(partners, {
                STAGE_PARTNER_APPROVED: "Approved Partner", STAGE_PARTNER_DECLINED: "Declined"}, "Waiting for review"),
        },
        "waiting": [r[1] for r in overdue[:20]],
    }

    # The full picture for the staff dashboard (admin.html). Written every run
    # so the dashboard can show when the numbers were last checked.
    def label(kind, props):
        return labels.get(kind, {}).get(props.get(kind)) or pretty(props.get(kind))

    rows = []
    for code, it in sorted(by_code.items()):
        props = it["properties"]
        listing = str(props.get("listing_status") or "")
        left = on_hand[code] - reserved[code]
        rows.append({
            "code": code,
            "name": str(props.get("item_name") or code),
            "category": label("category", props) or "Other",
            "unit": label("unit", props),
            "listing": listing,
            "on_hand": on_hand[code],
            "reserved": reserved[code],
            "available": max(0, left),
            "low_level": num(props.get("low_stock_level")),
            "max_per_request": num(props.get("max_per_request")),
            "status": stock_state(left, num(props.get("low_stock_level"))) if listing != "discontinued" else "off",
            "total_received": received[code],
            "total_distributed": distributed[code],
            "last_received": today if code in got_delivery else str(props.get("last_received_date") or "")[:10],
            "last_counted": today if code in got_count else str(props.get("last_counted_date") or "")[:10],
            "location": str(props.get("storage_location") or ""),
            "partner": str(props.get("partner_source") or ""),
            "out_30": item_flow[code]["out_30"],
            "in_30": item_flow[code]["in_30"],
            "out_90": item_flow[code]["out_90"],
        })
    by_stage = {name: 0 for name in STAGE_NAMES.values()}
    open_list = []
    for c in cards:
        stage = STAGE_NAMES.get(c.get("pipelineStageId"))
        if not stage or c.get("status") != "open":
            continue
        by_stage[stage] += 1
        # Request number, stage and units only. No names or contact details: this file is public.
        open_list.append({"number": str(c.get("name") or "").split(" - ")[0][:20], "stage": stage,
                          "units": sum(parse_codes(field(c, FIELD_ITEM_CODES)).values()),
                          "created": str(c.get("createdAt") or "")[:10]})
    open_list.sort(key=lambda r: r["created"])
    save_json(INVENTORY_PATH, {
        "synced_at": now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "items": rows,
        "requests": {"by_stage": by_stage, "open": open_list[:200],
                     "fulfilled_7d": len([c for c in cards if c.get("pipelineStageId") == STAGE_FULFILLED
                                          and within_days(c.get("lastStageChangeAt"), 7)])},
        "deliveries_waiting": len([c for c in deliveries if c.get("status") == "open" and c.get("pipelineStageId")
                                   not in (STAGE_DELIVERY_CONFIRMED, STAGE_DELIVERY_REJECTED)]),
        "counts_waiting": len([c for c in counts if c.get("status") == "open" and c.get("pipelineStageId")
                               not in (STAGE_COUNT_CONFIRMED, STAGE_COUNT_REJECTED)]),
        "partners_waiting": len([c for c in partners if c.get("status") == "open" and c.get("pipelineStageId")
                                 not in (STAGE_PARTNER_APPROVED, STAGE_PARTNER_DECLINED)]),
        "partners_approved": len([c for c in partners if c.get("pipelineStageId") == STAGE_PARTNER_APPROVED]),
        "waiting_too_long": len(overdue),
        "requests_waiting_too_long": stale_requests,
        "problems": problems[:50],
        "flow": flow,
    })
    print("inventory.json written: %d items." % len(rows))

    if load_json(STATE_PATH, {}) != state:
        save_json(STATE_PATH, state)

    if current:
        print("Needs restocking: " + ", ".join("%s (%s)" % kv for kv in sorted(current.items())))
    for p in problems:
        print("Check: " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
