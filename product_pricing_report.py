"""
Odoo 16 - Product pricing report

Pulls the full product catalog (filtered by category) with cost
(standard_price), sales price (lst_price), and the resulting margin/markup -
regardless of whether the product actually sold last season. This
complements season_sales_report.py, which only covers products with real
season sales; this one is a pricing audit of the whole catalog.

Edit the CONFIG block below, then run:
    python3 product_pricing_report.py
"""

import csv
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

# Same pack-cost fix as season_sales_report.py - some products have cost
# entered for a purchase pack rather than the unit actually sold. Keyed by
# Internal Reference (default_code).
COST_PACK_SIZE_OVERRIDES = {
    "10003237": 100,       # RAM A3 HILLAL TO OFFICE 80G - cost entered for a pack of 100
    "6971751411503": 20,   # PAPIER PHOTO JOJO A4 180G DOUBLE FACE ME626-4 - pack of 20
}

OUTPUT_CSV = "Reports/product_pricing_report.csv"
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


domain = []
if PRODUCT_CATEGORY:
    domain.append(("categ_id.name", "=", PRODUCT_CATEGORY))

products = models.execute_kw(
    DB, uid, API_KEY,
    "product.product", "search_read",
    [domain],
    {"fields": ["default_code", "barcode", "name", "standard_price", "lst_price", "qty_available"]},
)

rows_data = []
no_price_data = []
for p in products:
    code = p["default_code"] or ""
    barcode = p["barcode"] or ""
    pack_size = COST_PACK_SIZE_OVERRIDES.get(code, 1)
    cost = p["standard_price"] / pack_size
    price = p["lst_price"]

    if not price or not cost:
        no_price_data.append({"name": p["name"], "code": code, "barcode": barcode, "cost": cost, "price": price})
        continue

    margin_pct = (price - cost) / price * 100
    markup_pct = (price - cost) / cost * 100

    rows_data.append({
        "name": p["name"],
        "code": code,
        "barcode": barcode,
        "cost": round(cost, 2),
        "price": round(price, 2),
        "margin_pct": round(margin_pct, 1),
        "markup_pct": round(markup_pct, 1),
        "stock": p["qty_available"],
    })

rows_data.sort(key=lambda r: r["margin_pct"])

with open_output_csv(OUTPUT_CSV) as f:
    output_path = f.name
    writer = csv.writer(f)
    writer.writerow(["Product", "Internal Reference", "Barcode", "Cost", "Sales Price", "Margin %", "Markup %", "Current Stock"])
    for r in rows_data:
        writer.writerow([r["name"], r["code"], r["barcode"], r["cost"], r["price"], r["margin_pct"], r["markup_pct"], r["stock"]])
    for n in no_price_data:
        writer.writerow([n["name"], n["code"], n["barcode"], n["cost"], n["price"], "N/A - missing cost or price", "", ""])

print(f"Done. {len(rows_data)} priced products + {len(no_price_data)} missing cost/price, written to {output_path}")

# ---- Pricing consistency analysis ----
if rows_data:
    margins = sorted(r["margin_pct"] for r in rows_data)
    mean_margin = statistics.mean(margins)
    median_margin = statistics.median(margins)
    q1, _, q3 = statistics.quantiles(margins, n=4, method="inclusive")
    iqr = q3 - q1
    low_cut = q1 - 1.5 * iqr
    high_cut = q3 + 1.5 * iqr

    print("\n--- Catalog pricing analysis ---")
    print(f"{len(rows_data)} products with both cost and price set (of {len(products)} total in category)")
    print(f"Average margin: {mean_margin:.1f}% (median {median_margin:.1f}%)")
    print(f"Middle 50% of products (Q1-Q3): {q1:.1f}% to {q3:.1f}% (IQR {iqr:.1f} points)")
    if iqr < 10:
        print("-> Pricing looks CONSISTENT across the catalog.")
    elif iqr < 20:
        print("-> Pricing is MODERATELY consistent - a noticeable spread worth reviewing.")
    else:
        print("-> Pricing is INCONSISTENT across the catalog.")

    negative_margin = sorted((r for r in rows_data if r["margin_pct"] < 0), key=lambda r: r["margin_pct"])
    if negative_margin:
        print(f"\n{len(negative_margin)} products priced BELOW cost:")
        for r in negative_margin[:10]:
            print(f"  {r['name']}: cost {r['cost']}, price {r['price']}, margin {r['margin_pct']}%")

    low_outliers = sorted((r for r in rows_data if 0 <= r["margin_pct"] < low_cut), key=lambda r: r["margin_pct"])
    high_outliers = sorted((r for r in rows_data if r["margin_pct"] > high_cut), key=lambda r: -r["margin_pct"])

    if low_outliers:
        print(f"\nLow-margin outliers (below {low_cut:.1f}%, excluding negative-margin items above):")
        for r in low_outliers[:5]:
            print(f"  {r['name']}: {r['margin_pct']}% margin")
    if high_outliers:
        print(f"\nHigh-margin outliers (above {high_cut:.1f}%):")
        for r in high_outliers[:5]:
            print(f"  {r['name']}: {r['margin_pct']}% margin")

if no_price_data:
    print(f"\n{len(no_price_data)} products missing cost and/or sales price (can't compute margin) - see CSV bottom rows.")
