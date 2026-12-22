#!/usr/bin/env python3
"""Keep the public request form and the Go High Level inventory in step.

Runs in GitHub Actions on a schedule. Each run:
  1. Reads every Resource Item record from Go High Level (Vital Signs).
  2. Reads every card on the Resource Requests pipeline.
  3. Takes stock out of inventory for cards in "Fulfilled" that have not been
     deducted yet, and marks those cards as deducted.
  4. Recalculates "Quantity Reserved" from cards still in progress.
  5. Writes catalog.json, the list the public form shows.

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

CATALOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "catalog.json")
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


def fetch_requests():
    cards, page = [], 1
    names = {"pipelineId": PIPELINE_ID, "locationId": LOCATION_ID}
    while True:
        query = dict(names, limit=100, page=page, status="all")
        try:
            res = api("GET", "/opportunities/search", query=query)
        except RuntimeError:
            if "pipelineId" not in names:
                raise
            # Older accounts expect snake_case names on this endpoint.
            names = {"pipeline_id": PIPELINE_ID, "location_id": LOCATION_ID}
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


def main():
    if not TOKEN:
        print("GHL_TOKEN is not set. Add it under the repository's Settings > Secrets and variables > Actions. Skipping this run.")
        return 0

    items = fetch_items()
    cards = fetch_requests()
    labels = option_labels()
    print("Read %d inventory items and %d request cards." % (len(items), len(cards)))

    by_code = {}
    for it in items:
        code = str(it.get("properties", {}).get("item_code") or "").strip().upper()
        if code:
            by_code[code] = it

    on_hand = {c: num(it["properties"].get("quantity_on_hand")) for c, it in by_code.items()}
    distributed = {c: num(it["properties"].get("total_distributed")) for c, it in by_code.items()}
    reserved = {c: 0 for c in by_code}
    problems = []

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
            stamp = "Deducted " + datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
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
        if change:
            print("Updating %s: %s" % (code, change))
            if not DRY_RUN:
                api("PUT", "/objects/%s/records/%s" % (OBJECT_KEY, it["id"]),
                    query={"locationId": LOCATION_ID}, body={"properties": change})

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

    old = {}
    if os.path.exists(CATALOG_PATH):
        with open(CATALOG_PATH) as fh:
            old = json.load(fh)
    if old.get("items") != catalog:
        doc = {"updated_at": datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "items": catalog}
        if not DRY_RUN:
            with open(CATALOG_PATH, "w") as fh:
                json.dump(doc, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
        print("catalog.json updated: %d items listed." % len(catalog))
    else:
        print("catalog.json already current: %d items listed." % len(catalog))

    low = [c for c, it in by_code.items()
           if it["properties"].get("listing_status") == "active"
           and on_hand[c] - reserved[c] <= num(it["properties"].get("low_stock_level"))]
    if low:
        print("Low stock: " + ", ".join(sorted(low)))
    for p in problems:
        print("Check: " + p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
