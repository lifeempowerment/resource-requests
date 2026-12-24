# Vital Signs Ministry: Resource Requests

A public request form plus an inventory sync, built around the Vital Signs Go High Level (GHL) account.

## Addresses

| Page | Address to share | Who it is for |
|---|---|---|
| Request form | https://resourcerequest.vitalsignsministry.org | The public |
| Master dashboard | https://resourcedashboard.vitalsignsministry.org | Staff only |
| Inventory dashboard | https://inventorydashboard.vitalsignsministry.org | Staff only |
| Partner sign-up | https://resourcepartner.vitalsignsministry.org | Churches, ministries and nonprofits |
| Delivery log | https://deliverylog.vitalsignsministry.org | Staff only |

These are redirects set in GHL (Settings > Domains & URL Redirects > vitalsignsministry.org > URL Redirects). Each one forwards to the page hosted at `lifeempowerment.github.io/resource-requests/`, so the browser's address bar shows that address once the page opens.

## How it works

1. **Inventory lives in GHL.** Open GHL, then **Resource Items** in the left menu. Each item has a code, category, quantity on hand, limit per request, low stock level, partner source, storage location and more.
2. **People request items on the form** (`index.html`, hosted with GitHub Pages). The form shows only items marked *Active* that have stock available.
3. **The form sends the request to GHL.** A GHL workflow creates or updates the contact, adds a card to the **Resource Requests** pipeline (stage: New Request), then:
   - texts and emails the requester a confirmation
   - texts and emails staff the full request
4. **Staff move the card** through the pipeline. Moving it to *Approved*, *Ready for Pickup / Delivery*, *Fulfilled* or *Denied / Cancelled* automatically texts and emails the requester.
5. **Stock updates itself.** About once an hour, `scripts/sync_inventory.py` runs on GitHub (it is scheduled every 10 minutes, but GitHub usually runs it every 30 to 60) and:
   - subtracts items on *Fulfilled* cards from Quantity On Hand (once per card)
   - counts items on open cards as Reserved
   - rewrites `catalog.json`, which is what the public form reads

## Extras

- **Spanish:** the request form has an Español button. Answers still reach staff in English, with a "Prefers Spanish" note on the request. Requesters who use the Spanish form get their confirmation and status texts and emails in Spanish.
- **Partner deliveries:** staff log a delivery on `receive.html` (same address as the form, ending in `/receive.html`). It emails the team and adds a card to the **Partner Deliveries** pipeline. Stock goes up only after someone drags the card to **Confirmed - Add to Stock**.
- **Master dashboard:** `master.html` is the one page for running the whole program. It shows totals, a "Needs attention" list, how many cards sit in each stage of all four boards, units in and out by month for the last 12 months, where items went in the last 90 days (by category, who it was for, pickup or delivery, most given items), every item with its 30-day pace and days of stock left, and the latest stock movements. It reloads itself every 5 minutes. Select **Customize** to show, hide, reorder or widen sections, pick the total tiles and inventory columns, set the chart length and the "days of stock left" warning, or switch to compact rows. Those choices are saved in that browser only, so each person has their own view, and **Reset to the standard layout** undoes them. Tiles, categories and item names are clickable: they filter the inventory or open an item's details. It shows item names and card numbers only, never a person's name. Open the card in the CRM for the person.
- **Inventory dashboard:** `admin.html` (same address as the form, ending in `/admin.html`) shows every item with on hand, promised and available numbers, what is low or out, and how many requests, deliveries and counts are waiting. It can be printed or downloaded as a spreadsheet. Numbers come from `inventory.json`, refreshed about once an hour.
- **Taking inventory:** on the dashboard, open **Take inventory**, type what is on the shelf and send. It emails the team and adds a card to the **Stock Counts** pipeline. Quantity On Hand changes only after someone drags the card to **Confirmed - Apply Count**. A confirmed count is the final word: it replaces the on-hand number, so confirm waiting deliveries first.
- **Low-stock alerts:** when an item drops to its Low Stock Level, or runs out, staff get one email and an in-app alert.
- **Weekly summary:** every Monday morning staff get an email with the week's requests, deliveries and what needs restocking.

Alerts and the weekly summary need two things: the `GHL_TOKEN` secret below, and a repository **variable** named `NOTICE_WEBHOOK_URL` (Settings > Secrets and variables > Actions > Variables) holding the webhook address of the "Resource Inventory | Staff notices" workflow in GHL.

## Partners and churches

The bottom of the request form invites churches, ministries and nonprofits to register as a partner (`/partner.html`). The same page lets a current partner send a bulk request.

1. The partner fills in the form: organization, contact person, who they serve, the bulk items and quantities they need, how often, and pickup or delivery.
2. GHL saves the contact (tag `resource partner applicant`), adds a card to the **Resource Partners** pipeline in **New Application**, and saves the full form as a note.
3. The team gets an email, a text and an in-app alert. The partner gets a text and an email with a reference number (`PA-...`).
4. Staff drag the card to **Approved Partner** or **Declined**. Approved partners get the tag `resource partner` and instructions for sending bulk requests.
5. The dashboard shows how many partner forms are waiting for review.

## Reminders and flyers

- **Waiting reminder.** Each weekday morning the sync emails the team if anything has sat too long: a request 2 days in New Request or Under Review, 5 days in Approved or Ready, or a delivery, stock count or partner form 3 days without review. Nothing is sent when nothing is waiting. The dashboard also shows a red "Requests waiting too long" count.
- **Weekly summary.** Mondays. It now includes new partner forms, partner forms waiting, and approved partners.
- **Staff guide and flyers** (`/staff.html`, linked from the dashboard). One page with every link, the day-to-day steps, and two flyers to print: a bilingual "request supplies" flyer and a partner flyer, each with a QR code.
- **Partner page in Spanish.** The partner form has the same Español switch as the request form. Answers still reach staff in English, with a note when the form was filled in Spanish. The partner's confirmation messages are in English.

## Day to day

| I want to... | Do this |
| --- | --- |
| Add stock from a partner delivery | Log it on the delivery page (`/receive.html`), then drag the card to **Confirmed - Add to Stock** in the Partner Deliveries pipeline. Or edit **Quantity On Hand** by hand in Resource Items |
| Add a new item | GHL > Resource Items > Add. Give it a unique **Item Code** and set **Listing Status** to Active |
| Hide an item from the public | Set **Listing Status** to Hidden |
| Do a physical count | Dashboard (`/admin.html`) > **Take inventory**, then drag the card to **Confirmed - Apply Count** in the Stock Counts pipeline |
| See everything in stock | Open the dashboard (`/admin.html`) |
| See the whole program at a glance | Open the master dashboard (`/master.html`) |
| Approve or fill a request | GHL > Opportunities > Resource Requests pipeline > drag the card to the next stage |
| Review a church or partner that signed up | GHL > Opportunities > **Resource Partners** pipeline. Drag the card to **Approved Partner** (they get a text and an email) or **Declined** (they get an email) |
| Fill a partner's bulk request | Arrange it with the partner, hand the items over, then record what left the shelf with **Take inventory** on the dashboard. Bulk items are not taken out of stock automatically |

Do not edit **Quantity Reserved** or the **Stock Deducted** field on cards by hand. The sync owns those.

## One-time setup: the sync token

The sync needs a GHL Private Integration token, stored as a GitHub secret. Nobody else should ever see it.

1. In GHL (Vital Signs sub-account): **Settings > Private Integrations > Create new integration**. Name it "Resource inventory sync".
2. Scopes: View and Edit Objects Schema/Records (objects), View and Edit Opportunities, View Custom Fields, View Locations custom fields.
3. Copy the token.
4. In this GitHub repository: **Settings > Secrets and variables > Actions > New repository secret**. Name: `GHL_TOKEN`. Paste the token as the value.
5. Go to the **Actions** tab > **Sync inventory** > **Run workflow** to test.

Until this is done, the form still works and requests still reach GHL, but the item list on the form is whatever is in `catalog.json` and stock does not update on its own.

## Files

- `index.html`: the public form (settings are in the `CONFIG` block near the bottom)
- `receive.html`: the staff delivery-log page
- `master.html`: the master dashboard (stock, movement, boards, what needs attention)
- `admin.html`: the staff inventory dashboard and stock count page
- `partner.html`: the partner and church sign-up and bulk request form
- `staff.html`: the staff guide, with links to every page and two printable QR-code flyers
- `inventory.json`: the full stock picture the dashboard shows (written by the sync)
- `catalog.json`: the item list the form shows (written by the sync)
- `items-all.json`: every item, without quantities, for the delivery page (written by the sync)
- `sync-state.json`: which alerts were already sent (written by the sync)
- `scripts/sync_inventory.py`: the inventory sync
- `.github/workflows/sync-inventory.yml`: runs the sync on a schedule
