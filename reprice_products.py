"""
Odoo 16 - Repricing proposal

Brings updated supplier costs (from cost_updates.csv) into the catalog, then
raises the sales price on any product whose margin sits below the catalog's
own healthy median - closing the margin gap found in product_pricing_report
/ price_realization_gap without touching products that are already priced
well. Output is a proposal for review; nothing is written to Odoo here
(see apply_price_update.py for that, separate and dry-run by default).

Rule: for every product currently below the catalog median margin, bump its
price up to exactly the median margin (rounded to the nearest whole unit).
Products already at or above the median are left untouched.

Edit the CONFIG block below, then run:
    python3 reprice_products.py
"""

import csv
import math
import os
import statistics
import xmlrpc.client
from datetime import datetime

# ---- CONFIG: EDIT THESE ----
URL = "http://192.168.1.5/"     # your Odoo URL, no trailing slash
DB = "khotwa"                      # database name
USERNAME = "Elhabib"      # Odoo login
API_KEY = "fc2614ffe99cd221ac7ef24a6c6c350b7a6ee96a"                 # Settings > Users & Companies > Users > your user > API Keys

# Only include products in this category. Set to None to include all categories.
PRODUCT_CATEGORY = "Stationery & Office Supplies"

# Same pack-cost fix as the other scripts - used only for products that
# don't have an entry in cost_updates.csv (a new cost there is trusted as
# already being the correct per-unit figure).
COST_PACK_SIZE_OVERRIDES = {
    "10003237": 100,       # RAM A3 HILLAL TO OFFICE 80G - cost entered for a pack of 100
    "6971751411503": 20,   # PAPIER PHOTO JOJO A4 180G DOUBLE FACE ME626-4 - pack of 20
}

COST_UPDATES_CSV = "Reports/cost_updates.csv"   # Internal Reference, New Cost - fill in what changed
OUTPUT_CSV = "Reports/repricing_proposal.csv"
# -----------------------------

common = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common")
uid = common.authenticate(DB, USERNAME, API_KEY, {})
if not uid:
    raise SystemExit("Login failed - check URL, DB, username, or API key.")

models = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object")


def open_output_csv(path):
    try:
        return open(path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:
        base, ext = os.path.splitext(path)
        fallback = f"{base}_{datetime.now():%Y%m%d_%H%M%S}{ext}"
        print(f"'{path}' is locked (probably open in Excel) - saving to '{fallback}' instead.")
        return open(fallback, "w", newline="", encoding="utf-8-sig")


def load_cost_updates(path):
    updates = {}
    if not os.path.exists(path):
        return updates
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            code = (row.get("Internal Reference") or "").strip()
            value = (row.get("New Cost") or "").strip()
            if code and value:
                updates[code] = float(value)
    return updates


cost_updates = load_cost_updates(COST_UPDATES_CSV)
print(f"Loaded {len(cost_updates)} new cost(s) from {COST_UPDATES_CSV}.")

domain = []
if PRODUCT_CATEGORY:
    domain.append(("categ_id.name", "=", PRODUCT_CATEGORY))

products = models.execute_kw(
    DB, uid, API_KEY,
    "product.product", "search_read",
    [domain],
    {"fields": ["default_code", "name", "standard_price", "lst_price"]},
)

rows_data = []
no_price_data = []
for p in products:
    code = p["default_code"] or ""
    old_price = p["lst_price"]

    if code in cost_updates:
        effective_cost = cost_updates[code]
    else:
        pack_size = COST_PACK_SIZE_OVERRIDES.get(code, 1)
        effective_cost = p["standard_price"] / pack_size

    if not old_price or not effective_cost:
        no_price_data.append({"name": p["name"], "cost": effective_cost, "price": old_price})
        continue

    old_margin_pct = (old_price - effective_cost) / old_price * 100

    rows_data.append({
        "code": code,
        "name": p["name"],
        "raw_cost": p["standard_price"],
        "new_cost_input": cost_updates.get(code),
        "effective_cost": effective_cost,
        "old_price": old_price,
        "old_margin_pct": old_margin_pct,
    })

# ---- Floor: the catalog's own median margin ----
median_margin_pct = statistics.median(r["old_margin_pct"] for r in rows_data)
print(f"Catalog median margin (the floor): {median_margin_pct:.1f}%")

for r in rows_data:
    if r["old_margin_pct"] < median_margin_pct:
        target_price = r["effective_cost"] / (1 - median_margin_pct / 100)
        # Never let whole-number rounding push the price below what it
        # already is - this is a floor being raised, not a re-price down.
        new_price = max(round(target_price), math.ceil(r["old_price"]))
    else:
        new_price = r["old_price"]

    new_margin_pct = (new_price - r["effective_cost"]) / new_price * 100 if new_price else 0.0

    cost_changed = r["effective_cost"] != r["raw_cost"]
    price_changed = new_price != r["old_price"]

    r["new_price"] = new_price
    r["new_margin_pct"] = new_margin_pct
    r["changed"] = cost_changed or price_changed

    # What to show in the "New Cost" column: the explicit override if given,
    # otherwise the pack-size-corrected cost if that's what changed it,
    # otherwise blank (nothing about the cost is changing).
    if r["new_cost_input"] is not None:
        r["new_cost_display"] = r["new_cost_input"]
    elif cost_changed:
        r["new_cost_display"] = round(r["effective_cost"], 2)
    else:
        r["new_cost_display"] = ""

rows_data.sort(key=lambda r: -(r["new_price"] - r["old_price"]))

with open_output_csv(OUTPUT_CSV) as f:
    output_path = f.name
    writer = csv.writer(f)
    writer.writerow([
        "Product", "Internal Reference", "Old Cost", "New Cost", "Effective Cost",
        "Old Sales Price", "New Sales Price", "Old Margin %", "New Margin %", "Changed?",
    ])
    for r in rows_data:
        writer.writerow([
            r["name"], r["code"], round(r["raw_cost"], 2), r["new_cost_display"], round(r["effective_cost"], 2),
            round(r["old_price"], 2), r["new_price"], round(r["old_margin_pct"], 1), round(r["new_margin_pct"], 1),
            "Yes" if r["changed"] else "No",
        ])

print(f"Done. {len(rows_data)} products written to {output_path}")

# ---- Summary ----
bumped = [r for r in rows_data if r["new_price"] != r["old_price"]]
if bumped:
    total_increase = sum(r["new_price"] - r["old_price"] for r in bumped)
    avg_increase_pct = statistics.mean(
        (r["new_price"] - r["old_price"]) / r["old_price"] * 100 for r in bumped
    )
    print(f"\n{len(bumped)} of {len(rows_data)} products get a price bump.")
    print(f"Total price increase across all bumped products: {total_increase:,.2f}")
    print(f"Average price increase (of bumped products): {avg_increase_pct:.1f}%")
else:
    print("\nNo products fall below the median margin - nothing to bump.")

cost_only = [r for r in rows_data if r["changed"] and r["new_price"] == r["old_price"]]
if cost_only:
    print(f"{len(cost_only)} products get a cost correction only (price already healthy, no bump needed).")

if no_price_data:
    print(f"\n{len(no_price_data)} products skipped - missing cost or sales price entirely.")
