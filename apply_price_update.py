"""
Odoo 16 - Apply price update

Reads repricing_proposal.csv (from reprice_products.py - hand-edit it first
if you want to skip or tweak specific rows) and writes the "Effective Cost"
and "New Sales Price" columns back into Odoo as standard_price/lst_price,
for every row marked Changed? = Yes.

Safety:
  - DRY_RUN = True by default. In dry-run, nothing is written - it only
    prints exactly what it would change, so you can review before it's real.
  - Before writing for real, it exports a timestamped backup CSV of the
    current live cost/price for every product about to change, so you can
    roll back by hand if something looks wrong afterward.

Edit the CONFIG block below, then run:
    python3 apply_price_update.py
"""

import csv
import xmlrpc.client
from datetime import datetime

# ---- CONFIG: EDIT THESE ----
URL = "http://192.168.1.5/"     # your Odoo URL, no trailing slash
DB = "khotwa"                      # database name
USERNAME = "Elhabib"      # Odoo login
API_KEY = "fc2614ffe99cd221ac7ef24a6c6c350b7a6ee96a"                 # Settings > Users & Companies > Users > your user > API Keys

INPUT_CSV = "Reports/repricing_proposal.csv"

# True = preview only, nothing written to Odoo. Set to False to actually
# write the new cost/price. Review the dry-run output first.
DRY_RUN = True
# -----------------------------

common = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common")
uid = common.authenticate(DB, USERNAME, API_KEY, {})
if not uid:
    raise SystemExit("Login failed - check URL, DB, username, or API key.")

models = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object")

with open(INPUT_CSV, newline="", encoding="utf-8-sig") as f:
    proposal_rows = list(csv.DictReader(f))

changed_rows = [r for r in proposal_rows if (r.get("Changed?") or "").strip().lower() == "yes"]
print(f"{len(changed_rows)} of {len(proposal_rows)} rows in {INPUT_CSV} are marked Changed? = Yes.")

skipped_no_code = [r for r in changed_rows if not (r.get("Internal Reference") or "").strip()]
changed_rows = [r for r in changed_rows if (r.get("Internal Reference") or "").strip()]
if skipped_no_code:
    print(f"Skipping {len(skipped_no_code)} row(s) with no Internal Reference - can't safely match them to a product.")

if not changed_rows:
    raise SystemExit("Nothing to do.")

codes = [r["Internal Reference"].strip() for r in changed_rows]
products = models.execute_kw(
    DB, uid, API_KEY,
    "product.product", "search_read",
    [[("default_code", "in", codes)]],
    {"fields": ["id", "default_code", "name", "standard_price", "lst_price"]},
)
product_by_code = {p["default_code"]: p for p in products}

plan = []
missing = []
for row in changed_rows:
    code = row["Internal Reference"].strip()
    product = product_by_code.get(code)
    if not product:
        missing.append(row)
        continue
    plan.append({
        "id": product["id"],
        "code": code,
        "name": product["name"],
        "live_cost": product["standard_price"],
        "live_price": product["lst_price"],
        "new_cost": float(row["Effective Cost"]),
        "new_price": float(row["New Sales Price"]),
    })

if missing:
    print(f"\n{len(missing)} row(s) couldn't be matched to a product in Odoo (Internal Reference not found):")
    for row in missing[:10]:
        print(f"  {row.get('Product')} [{row.get('Internal Reference')}]")

if DRY_RUN:
    print(f"\nDRY RUN - no changes written. {len(plan)} product(s) would be updated:")
    for item in plan:
        print(
            f"  {item['name']} [{item['code']}]: "
            f"cost {item['live_cost']:.2f} -> {item['new_cost']:.2f}, "
            f"price {item['live_price']:.2f} -> {item['new_price']:.2f}"
        )
    print("\nSet DRY_RUN = False in the CONFIG block once you've reviewed this, then run again to apply for real.")
else:
    backup_path = f"Reports/price_update_backup_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with open(backup_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["Product", "Internal Reference", "Cost (before)", "Sales Price (before)"])
        for item in plan:
            writer.writerow([item["name"], item["code"], item["live_cost"], item["live_price"]])
    print(f"Backup of current cost/price for {len(plan)} product(s) written to {backup_path}")

    written = 0
    for item in plan:
        models.execute_kw(
            DB, uid, API_KEY,
            "product.product", "write",
            [[item["id"]], {"standard_price": item["new_cost"], "lst_price": item["new_price"]}],
        )
        written += 1

    print(f"Wrote new cost/price for {written} product(s) to Odoo.")
    print(f"If anything looks wrong, the pre-change values are in {backup_path}.")
