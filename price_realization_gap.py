"""
Odoo 16 - Price realization gap report

Merges the catalog price list (product_pricing_report.py's data source)
with what actually got rung up at the POS last season
(season_sales_report.py's data source), per product, and surfaces the gap:
where the register price consistently undercuts the list price, margin
leaks out without ever showing up in the product master data.

For every product sold last season, this computes:
  - Catalog margin %      (List Price vs Cost)
  - Realized margin %     (actual average POS selling price vs Cost)
  - Margin Gap            (Catalog margin % minus Realized margin %)
  - Revenue Left on Table (List Price - Avg Realized Price) x Qty Sold
    i.e. what extra revenue you'd have made selling every unit at list
    price instead of what was actually charged.

Ranked by Revenue Left on Table, biggest dollar leaks first.

Edit the CONFIG block below, then run:
    python3 price_realization_gap.py
"""

import csv
import os
import re
import xmlrpc.client
from datetime import datetime

# ---- CONFIG: EDIT THESE ----
URL = "http://192.168.1.5/"     # your Odoo URL, no trailing slash
DB = "khotwa"                      # database name
USERNAME = "Elhabib"      # Odoo login
API_KEY = "fc2614ffe99cd221ac7ef24a6c6c350b7a6ee96a"                 # Settings > Users & Companies > Users > your user > API Keys

DATE_FROM = "2025-09-25 00:00:00"
DATE_TO = "2025-12-31 23:59:59"

# Only include products in this category. Set to None to include all categories.
PRODUCT_CATEGORY = "Stationery & Office Supplies"

# Same pack-cost fix as the other two scripts - some products have cost
# entered for a purchase pack rather than the unit actually sold. Keyed by
# Internal Reference (default_code).
COST_PACK_SIZE_OVERRIDES = {
    "10003237": 100,       # RAM A3 HILLAL TO OFFICE 80G - cost entered for a pack of 100
    "6971751411503": 20,   # PAPIER PHOTO JOJO A4 180G DOUBLE FACE ME626-4 - pack of 20
}

OUTPUT_CSV = "Reports/price_realization_gap.csv"
# -----------------------------

common = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common")
uid = common.authenticate(DB, USERNAME, API_KEY, {})
if not uid:
    raise SystemExit("Login failed - check URL, DB, username, or API key.")

models = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object")


def strip_code_prefix(name):
    """Odoo's display_name for a product is "[code] Name" - strip that
    prefix so the CSV's Product column sorts/groups by the actual name
    instead of the internal reference code."""
    return re.sub(r"^\[[^\]]*\]\s*", "", name)


def open_output_csv(path):
    try:
        return open(path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:
        base, ext = os.path.splitext(path)
        fallback = f"{base}_{datetime.now():%Y%m%d_%H%M%S}{ext}"
        print(f"'{path}' is locked (probably open in Excel) - saving to '{fallback}' instead.")
        return open(fallback, "w", newline="", encoding="utf-8-sig")


# ---- Season sales: qty and revenue actually rung up per product ----
domain = [
    ("order_id.date_order", ">=", DATE_FROM),
    ("order_id.date_order", "<=", DATE_TO),
    ("order_id.state", "in", ["paid", "done", "invoiced"]),
]
if PRODUCT_CATEGORY:
    domain.append(("product_id.categ_id.name", "=", PRODUCT_CATEGORY))

lines = models.execute_kw(
    DB, uid, API_KEY,
    "pos.order.line", "search_read",
    [domain],
    {"fields": ["product_id", "qty", "price_unit"]},
)

sold = {}
for line in lines:
    pid, pname = line["product_id"]
    entry = sold.setdefault(pid, {"name": strip_code_prefix(pname), "qty": 0.0, "revenue": 0.0})
    entry["qty"] += line["qty"]
    entry["revenue"] += line["qty"] * line["price_unit"]

product_ids = list(sold.keys())

# ---- Catalog data: cost and list price for those same products ----
products = models.execute_kw(
    DB, uid, API_KEY,
    "product.product", "read",
    [product_ids],
    {"fields": ["default_code", "standard_price", "lst_price"]},
)

rows_data = []
for p in products:
    pid = p["id"]
    data = sold[pid]
    qty = data["qty"]
    if not qty:
        continue  # net-zero season (e.g. sale + full refund), nothing to compare

    code = p["default_code"] or ""
    pack_size = COST_PACK_SIZE_OVERRIDES.get(code, 1)
    cost = p["standard_price"] / pack_size
    list_price = p["lst_price"] / pack_size

    avg_realized_price = data["revenue"] / qty
    catalog_margin_pct = ((list_price - cost) / list_price * 100) if list_price else None
    realized_margin_pct = ((avg_realized_price - cost) / avg_realized_price * 100) if avg_realized_price else None

    margin_gap = None
    if catalog_margin_pct is not None and realized_margin_pct is not None:
        margin_gap = catalog_margin_pct - realized_margin_pct

    revenue_left_on_table = (list_price - avg_realized_price) * qty if list_price else 0.0

    rows_data.append({
        "name": data["name"],
        "code": code,
        "cost": round(cost, 2),
        "list_price": round(list_price, 2),
        "catalog_margin_pct": round(catalog_margin_pct, 1) if catalog_margin_pct is not None else None,
        "qty": qty,
        "avg_realized_price": round(avg_realized_price, 2),
        "realized_margin_pct": round(realized_margin_pct, 1) if realized_margin_pct is not None else None,
        "margin_gap": round(margin_gap, 1) if margin_gap is not None else None,
        "revenue_left_on_table": round(revenue_left_on_table, 2),
    })

rows_data.sort(key=lambda r: -r["revenue_left_on_table"])

with open_output_csv(OUTPUT_CSV) as f:
    output_path = f.name
    writer = csv.writer(f)
    writer.writerow([
        "Product", "Internal Reference", "Cost", "List Price", "Catalog Margin %",
        "Qty Sold (last season)", "Avg Realized Price", "Realized Margin %",
        "Margin Gap (points)", "Revenue Left on Table",
    ])
    for r in rows_data:
        writer.writerow([
            r["name"], r["code"], r["cost"], r["list_price"], r["catalog_margin_pct"],
            r["qty"], r["avg_realized_price"], r["realized_margin_pct"],
            r["margin_gap"], r["revenue_left_on_table"],
        ])

print(f"Done. {len(rows_data)} products written to {output_path}")

# ---- Summary ----
if rows_data:
    total_left_on_table = sum(r["revenue_left_on_table"] for r in rows_data)
    leaking = [r for r in rows_data if r["revenue_left_on_table"] > 0]
    over_list = [r for r in rows_data if r["revenue_left_on_table"] < 0]

    print("\n--- Price realization summary ---")
    print(f"Total revenue left on the table this season: {total_left_on_table:,.2f}")
    print(f"{len(leaking)} of {len(rows_data)} products sold below list price on average.")
    if over_list:
        print(f"{len(over_list)} products sold above list price on average (upsells, or list price is stale).")

    print("\nTop 10 leaks (biggest revenue left on table):")
    for r in rows_data[:10]:
        gap_str = f"{r['margin_gap']} pt gap" if r["margin_gap"] is not None else "n/a"
        print(f"  {r['name']}: {r['revenue_left_on_table']:,.2f} left on table "
              f"(list {r['list_price']} vs avg realized {r['avg_realized_price']}, {gap_str})")
