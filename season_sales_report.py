"""
Odoo 16 - Season sales report (POS)

Pulls last season's Point of Sale data and turns it into a purchasing
worksheet for next season:

  - Revenue, cost, and profit contributed per product (ranked by profit,
    not raw units - a slow mover with fat margin can outearn a fast mover
    with thin margin).
  - Current stock on hand, netted out of the suggested purchase qty.
  - Stockout detection: reconstructs on-hand stock through the season from
    stock.move history and flags products that hit zero, since their sales
    number understates real demand. Flagged products get an extra buffer.
  - A weekly breakdown (season_sales_weekly.csv) showing whether demand
    ramps up early in the season or stays flat - useful since next season
    usually starts earlier than the data window below covers.
  - Optional prior-season columns (PRIOR_SEASONS) for a trend instead of a
    single data point, if Odoo has more than one season of POS history.

Edit the CONFIG block below, then run:
    python3 season_sales_report.py
"""

import csv
import math
import os
import re
import statistics
import xmlrpc.client
from datetime import datetime, timedelta

# ---- CONFIG: EDIT THESE ----
URL = "http://192.168.1.5/"     # your Odoo URL, no trailing slash
DB = "khotwa"                      # database name
USERNAME = "Elhabib"      # Odoo login
API_KEY = "fc2614ffe99cd221ac7ef24a6c6c350b7a6ee96a"                 # Settings > Users & Companies > Users > your user > API Keys

DATE_FROM = "2025-09-25 00:00:00"
DATE_TO = "2025-12-31 23:59:59"

# Only include products in this category. Set to None to include all categories.
PRODUCT_CATEGORY = "Stationery & Office Supplies"

# Multiply last season's qty by this to get a projected demand for next season.
# 1.0 = same as last year. 1.2 = buy 20% more. Edit per your own judgement,
# or leave at 1.0 and adjust manually in the CSV afterwards.
BUFFER = 1.0

# Extra buffer (added on top of BUFFER) for products that hit zero stock
# at some point during the season - their sales number is capped by what
# was in stock, not by real demand.
STOCKOUT_BUFFER_BONUS = 0.3

# Optional: prior seasons to compare against, oldest first. Leave empty ([])
# to skip. Each entry is (label, date_from, date_to) in the same format as
# DATE_FROM/DATE_TO above.
PRIOR_SEASONS = [
    # ("2024 season", "2024-09-25 00:00:00", "2024-12-31 23:59:59"),
]

# Some products have their cost (standard_price) entered as the price of a
# purchase pack (e.g. a box of 100) rather than per unit actually sold in
# the POS, which makes their margin look catastrophically wrong. List known
# pack sizes here, keyed by the product's Internal Reference (the code shown
# in [] in the report), to divide the cost down to a per-unit figure before
# margin/profit is calculated.
COST_PACK_SIZE_OVERRIDES = {
    "10003237": 100,       # RAM A3 HILLAL TO OFFICE 80G - cost entered for a pack of 100
    "6971751411503": 20,   # PAPIER PHOTO JOJO A4 180G DOUBLE FACE ME626-4 - pack of 20
}

OUTPUT_CSV = "Reports/season_sales_report.csv"
WEEKLY_CSV = "Reports/season_sales_weekly.csv"
# -----------------------------

common = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/common")
uid = common.authenticate(DB, USERNAME, API_KEY, {})
if not uid:
    raise SystemExit("Login failed - check URL, DB, username, or API key.")

models = xmlrpc.client.ServerProxy(f"{URL}/xmlrpc/2/object")


def fetch_pos_lines(date_from, date_to, category):
    domain = [
        ("order_id.date_order", ">=", date_from),
        ("order_id.date_order", "<=", date_to),
        ("order_id.state", "in", ["paid", "done", "invoiced"]),
    ]
    if category:
        domain.append(("product_id.categ_id.name", "=", category))
    return models.execute_kw(
        DB, uid, API_KEY,
        "pos.order.line", "search_read",
        [domain],
        {"fields": ["product_id", "qty", "price_unit", "order_id"]},
    )


def detect_stockouts(product_ids, season_start_dt, season_end_dt, stock_now_by_id):
    """Reconstruct on-hand stock per product through the season from done
    stock.move records, and flag products that hit zero (or below) at some
    point before the season ended.
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    season_start_str = season_start_dt.strftime("%Y-%m-%d %H:%M:%S")
    season_end_str = season_end_dt.strftime("%Y-%m-%d %H:%M:%S")

    moves = models.execute_kw(
        DB, uid, API_KEY,
        "stock.move", "search_read",
        [[
            ("product_id", "in", product_ids),
            ("state", "=", "done"),
            ("date", ">=", season_start_str),
            ("date", "<=", now_str),
        ]],
        {"fields": ["product_id", "date", "product_qty", "location_id", "location_dest_id"]},
    )
    if not moves:
        return {}

    location_ids = sorted({
        loc_id
        for mv in moves
        for loc_id in (mv["location_id"][0], mv["location_dest_id"][0])
    })
    locations = models.execute_kw(
        DB, uid, API_KEY,
        "stock.location", "read",
        [location_ids],
        {"fields": ["usage"]},
    )
    usage_by_id = {loc["id"]: loc["usage"] for loc in locations}

    moves_by_product = {}
    for mv in moves:
        pid = mv["product_id"][0]
        src_usage = usage_by_id.get(mv["location_id"][0])
        dest_usage = usage_by_id.get(mv["location_dest_id"][0])
        if dest_usage == "internal" and src_usage != "internal":
            delta = mv["product_qty"]
        elif src_usage == "internal" and dest_usage != "internal":
            delta = -mv["product_qty"]
        else:
            delta = 0.0  # internal transfer or external-to-external, no net effect
        moves_by_product.setdefault(pid, []).append((mv["date"], delta))

    hit_zero_by_id = {}
    for pid, pid_moves in moves_by_product.items():
        pid_moves.sort(key=lambda m: m[0])
        total_delta = sum(delta for _, delta in pid_moves)
        current_qty = stock_now_by_id.get(pid, 0.0)
        running = current_qty - total_delta  # balance just before the season started
        hit_zero = running <= 0
        for date_str, delta in pid_moves:
            running += delta
            if date_str <= season_end_str and running <= 0:
                hit_zero = True
        hit_zero_by_id[pid] = hit_zero

    return hit_zero_by_id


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


# ---- Current season: qty, revenue, weekly buckets ----
lines = fetch_pos_lines(DATE_FROM, DATE_TO, PRODUCT_CATEGORY)

totals = {}
for line in lines:
    pid, pname = line["product_id"]
    entry = totals.setdefault(pid, {"name": strip_code_prefix(pname), "qty": 0.0, "revenue": 0.0})
    entry["qty"] += line["qty"]
    entry["revenue"] += line["qty"] * line["price_unit"]

product_ids = list(totals.keys())

products = models.execute_kw(
    DB, uid, API_KEY,
    "product.product", "read",
    [product_ids],
    {"fields": ["standard_price", "qty_available", "default_code"]},
)
cost_by_id = {p["id"]: p["standard_price"] for p in products}
stock_by_id = {p["id"]: p["qty_available"] for p in products}
default_code_by_id = {p["id"]: p["default_code"] for p in products}

# Weekly breakdown needs each line's order date.
order_ids = sorted({line["order_id"][0] for line in lines})
orders = models.execute_kw(
    DB, uid, API_KEY,
    "pos.order", "read",
    [order_ids],
    {"fields": ["date_order"]},
)
date_by_order = {o["id"]: o["date_order"] for o in orders}

season_start_dt = datetime.strptime(DATE_FROM, "%Y-%m-%d %H:%M:%S")
season_end_dt = datetime.strptime(DATE_TO, "%Y-%m-%d %H:%M:%S")
week_count = math.ceil(((season_end_dt - season_start_dt).days + 1) / 7)

weekly = {}
for line in lines:
    pid = line["product_id"][0]
    date_str = date_by_order.get(line["order_id"][0])
    if not date_str:
        continue
    order_dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M:%S")
    week_idx = max(0, min(week_count - 1, (order_dt - season_start_dt).days // 7))
    weekly.setdefault(pid, [0.0] * week_count)[week_idx] += line["qty"]

# ---- Stockouts (understated demand) ----
stockout_by_id = detect_stockouts(product_ids, season_start_dt, season_end_dt, stock_by_id)

# ---- Prior seasons, for a trend instead of one data point ----
prior_totals = {}
for label, pf, pt in PRIOR_SEASONS:
    prior_lines = fetch_pos_lines(pf, pt, PRODUCT_CATEGORY)
    ptotals = {}
    for line in prior_lines:
        pid = line["product_id"][0]
        ptotals[pid] = ptotals.get(pid, 0.0) + line["qty"]
    prior_totals[label] = ptotals

# ---- Build report rows, ranked by profit contributed ----
rows_data = []
for pid, data in totals.items():
    qty = data["qty"]
    revenue = data["revenue"]
    pack_size = COST_PACK_SIZE_OVERRIDES.get(default_code_by_id.get(pid), 1)
    cost = cost_by_id.get(pid, 0.0) / pack_size
    profit = revenue - cost * qty
    current_stock = stock_by_id.get(pid, 0.0)
    hit_zero = stockout_by_id.get(pid, False)

    avg_price = revenue / qty if qty else 0.0
    margin_pct = (profit / revenue * 100) if revenue else 0.0       # profit as % of what it sold for
    markup_pct = ((avg_price - cost) / cost * 100) if cost else None  # profit as % of what it cost you

    buffer = BUFFER + (STOCKOUT_BUFFER_BONUS if hit_zero else 0.0)
    projected_demand = math.ceil(qty * buffer)
    suggested_qty = max(0, projected_demand - math.floor(current_stock))
    total_purchase_price = round(cost * suggested_qty, 2)

    rows_data.append({
        "pid": pid,
        "name": data["name"],
        "qty": qty,
        "revenue": round(revenue, 2),
        "cost": cost,
        "avg_price": round(avg_price, 2),
        "profit": round(profit, 2),
        "margin_pct": round(margin_pct, 1),
        "markup_pct": round(markup_pct, 1) if markup_pct is not None else None,
        "current_stock": current_stock,
        "hit_zero": hit_zero,
        "projected_demand": projected_demand,
        "suggested_qty": suggested_qty,
        "total_purchase_price": total_purchase_price,
    })

rows_data.sort(key=lambda r: -r["profit"])

# ---- Main report ----
with open_output_csv(OUTPUT_CSV) as f:
    output_path = f.name
    writer = csv.writer(f)
    header = [
        "Product",
        "Qty Sold (last season)",
        "Revenue (last season)",
        "Cost per Unit",
        "Avg Selling Price",
        "Profit Contributed (last season)",
        "Margin % (profit / selling price)",
        "Markup % (profit / cost)",
        "Current Stock on Hand",
        "Hit Zero Stock In Season?",
    ]
    header += [f"Qty Sold ({label})" for label, _, _ in PRIOR_SEASONS]
    header += ["Projected Demand (next season)", "Suggested Purchase Qty", "Total Purchase Price"]
    writer.writerow(header)

    for r in rows_data:
        row = [
            r["name"], r["qty"], r["revenue"], r["cost"], r["avg_price"], r["profit"],
            r["margin_pct"], r["markup_pct"] if r["markup_pct"] is not None else "",
            r["current_stock"], "Yes" if r["hit_zero"] else "No",
        ]
        row += [prior_totals[label].get(r["pid"], 0) for label, _, _ in PRIOR_SEASONS]
        row += [r["projected_demand"], r["suggested_qty"], r["total_purchase_price"]]
        writer.writerow(row)

# ---- Weekly trend report ----
week_labels = []
for i in range(week_count):
    wk_start = season_start_dt + timedelta(days=7 * i)
    wk_end = min(wk_start + timedelta(days=6), season_end_dt)
    week_labels.append(f"Week {i + 1} ({wk_start.date()} to {wk_end.date()})")

with open_output_csv(WEEKLY_CSV) as f:
    weekly_output_path = f.name
    writer = csv.writer(f)
    writer.writerow(["Product"] + week_labels)
    for r in rows_data:
        bucket = weekly.get(r["pid"], [0.0] * week_count)
        writer.writerow([r["name"]] + bucket)

print(f"Done. {len(rows_data)} products written to {output_path} and {weekly_output_path}")

# ---- Margin consistency analysis ----
# Uses median/IQR rather than mean/std dev: a couple of bad cost-price data
# entries can produce wildly negative margins (e.g. cost accidentally set
# far above the selling price) and would otherwise blow out the average.
if rows_data:
    margins = sorted(r["margin_pct"] for r in rows_data)
    total_revenue = sum(r["revenue"] for r in rows_data)
    total_profit = sum(r["profit"] for r in rows_data)
    blended_margin = (total_profit / total_revenue * 100) if total_revenue else 0.0
    simple_avg_margin = statistics.mean(margins)
    median_margin = statistics.median(margins)

    q1, _, q3 = statistics.quantiles(margins, n=4, method="inclusive")
    iqr = q3 - q1
    low_cut = q1 - 1.5 * iqr
    high_cut = q3 + 1.5 * iqr

    print("\n--- Margin analysis ---")
    print(f"Revenue-weighted (blended) margin: {blended_margin:.1f}%")
    print(f"Simple average margin across {len(rows_data)} products: {simple_avg_margin:.1f}% (median {median_margin:.1f}%)")
    print(f"Middle 50% of products (Q1-Q3): {q1:.1f}% to {q3:.1f}%  (IQR {iqr:.1f} points)")
    if iqr < 10:
        print("-> Pricing looks CONSISTENT: most products sit within a tight band around the median.")
    elif iqr < 20:
        print("-> Pricing is MODERATELY consistent: there's a noticeable spread worth reviewing.")
    else:
        print("-> Pricing is INCONSISTENT: margins vary widely across products.")

    data_flags = sorted((r for r in rows_data if r["margin_pct"] < -100), key=lambda r: r["margin_pct"])
    low_outliers = sorted(
        (r for r in rows_data if r["margin_pct"] < low_cut and r["margin_pct"] >= -100),
        key=lambda r: r["margin_pct"],
    )
    high_outliers = sorted((r for r in rows_data if r["margin_pct"] > high_cut), key=lambda r: -r["margin_pct"])

    if data_flags:
        print(f"\nLikely DATA ISSUES (margin below -100% - cost far exceeds selling price, check standard_price or for free/promo lines):")
        for r in data_flags[:10]:
            print(f"  {r['name']}: {r['margin_pct']}% margin, cost {r['cost']:.2f} vs avg sold at {r['avg_price']:.2f}")
    if low_outliers:
        print(f"\nLow-margin outliers (below {low_cut:.1f}%, excluding likely data issues above):")
        for r in low_outliers[:5]:
            print(f"  {r['name']}: {r['margin_pct']}% margin, {r['revenue']:.2f} revenue")
    if high_outliers:
        print(f"\nHigh-margin outliers (above {high_cut:.1f}%):")
        for r in high_outliers[:5]:
            print(f"  {r['name']}: {r['margin_pct']}% margin, {r['revenue']:.2f} revenue")
