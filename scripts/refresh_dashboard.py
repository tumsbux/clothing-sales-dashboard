# -*- coding: utf-8 -*-
"""
Refresh embedded sales data in index.html / dashboard_เสื้อผ้า.html from MySQL "data-lake",
then leave the files ready for the workflow to commit & push.

Category: เสื้อผ้า (clothing)
Product filter: dim_product.igrcode = '08015'

Incremental refresh: only the current month plus the previous 1 month(s)
are queried live from MySQL on every run. Older, "closed" months are cached in
ARCHIVE_FILE (committed to the repo) and are never re-queried once archived — this keeps
each run fast (a couple of months of fact_sales scans instead of the full history) and
avoids long-running connections that can get dropped by MySQL.

Required environment variables (set as GitHub Actions repo secrets):
  DB_HOST, DB_PORT (default 3306), DB_USER, DB_PASSWORD, DB_NAME (default "data-lake")

--- 2026-07-30 patch ---
Added `as_of` (actual MAX(sodate) for the latest live-queried month) to the exported
JSON, and one-time str.replace() patches applied to the HTML template so the subtitle,
KPI card labels, and the "partial month" note under the trend chart compute their
month/day text from the live data instead of being hand-typed constants that go stale.
These replace()s are no-ops once the template already contains the dynamic version, so
this is safe to run indefinitely.
"""
import os, re, json, datetime, time
import pymysql

DB_HOST = os.environ['DB_HOST']
DB_PORT = int(os.environ.get('DB_PORT', '3306'))
DB_USER = os.environ['DB_USER']
DB_PASSWORD = os.environ['DB_PASSWORD']
DB_NAME = os.environ.get('DB_NAME', 'data-lake')

DASHBOARD_FILE = 'dashboard_เสื้อผ้า.html'
PRODUCT_FILTER_SQL = "p.igrcode = '08015'"
START_YM = '2025-01'
ARCHIVE_FILE = 'data_archive.json'
FRESH_MONTH_COUNT = 2  # always re-query the current month + this many prior months live


def connect():
    return pymysql.connect(host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
        database=DB_NAME, charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=30, read_timeout=300, write_timeout=300)


conn = connect()


def run(sql, params=None, retries=5):
    """Execute a query, transparently reconnecting if the MySQL connection drops mid-query."""
    global conn
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            cur = conn.cursor()
            if params is not None:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            return cur
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as e:
            last_err = e
            print(f"  [warn] DB connection error (attempt {attempt}/{retries}): {e}; reconnecting...")
            try:
                conn.close()
            except Exception:
                pass
            time.sleep(10 * attempt)
            conn = connect()
    raise last_err


def month_range(start_ym):
    today = datetime.date.today()
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    out = []
    while (y, m) <= (today.year, today.month):
        out.append(f'{y:04d}-{m:02d}')
        m += 1
        if m == 13:
            m = 1
            y += 1
    return out


def month_bounds(ym):
    y, m = int(ym[:4]), int(ym[5:7])
    start = f'{y:04d}-{m:02d}-01'
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    end = f'{ny:04d}-{nm:02d}-01'
    return start, end


months = month_range(START_YM)
latest_ym = months[-1]
n_months = len(months)

fresh_months = months[-FRESH_MONTH_COUNT:] if len(months) > FRESH_MONTH_COUNT else list(months)
fresh_set = set(fresh_months)

# ---- load archive (months already "closed" and never re-queried) ----
archive = {'prod_monthly': {}, 'branch_monthly': {}, 'branch_bills': {}, 'monthly_totals': {}}
if os.path.exists(ARCHIVE_FILE):
    try:
        with open(ARCHIVE_FILE, encoding='utf-8') as f:
            loaded = json.load(f)
        for k in archive:
            archive[k].update(loaded.get(k, {}))
    except Exception as e:
        print(f"  [warn] could not read {ARCHIVE_FILE}: {e}; starting with empty archive")

archived_yms = set(archive['monthly_totals'].keys())
to_query = [ym for ym in months if ym in fresh_set or ym not in archived_yms]

print(f"Months total: {n_months} ({months[0]}..{months[-1]}). "
      f"Already archived: {len(archived_yms & set(months))}. Querying live: {len(to_query)} -> {to_query}")

prod_desc = {}
branch_meta = {}
stock = {}
prod_monthly = {}      # iprod -> {ym: {qty, sales}}   (freshly queried months only)
branch_monthly = {}    # code  -> {ym: {qty, sales}}
branch_bills = {}      # code  -> {ym: bills}
monthly_totals = {}    # ym -> {qty, sales, bills}
as_of_date = None       # actual MAX(sodate) found within latest_ym, set below

cur = run(f"SELECT iprod, idesc FROM dim_product p WHERE {PRODUCT_FILTER_SQL}")
for r in cur.fetchall():
    prod_desc[r['iprod']] = r['idesc']

cur = run("SELECT code, name, dm_code, dm, rm_code, rm FROM dim_branch")
for r in cur.fetchall():
    branch_meta[r['code']] = r

def load_stock_resilient(iprods):
    """
    Load per-SKU stock & unit_cost without blocking on data-lake.product_stock_summary's
    08:30-09:10 BKK morning ETL metadata lock:
    1) Primary: MYWMS2023_ANALYTICS.ibl_onhand_cost_daily (populated nightly 23:00 BKK, ~1.1s, zero morning lock).
    2) Fallback A: data-lake.product_stock_summary with bounded 15s read_timeout (skips if locked/empty).
    3) Fallback B: previous embedded stock in index.html so sales refresh never crashes or wipes stock to 0.
    """
    out = {}
    if not iprods:
        return out
    placeholders = ','.join(['%s'] * len(iprods))

    try:
        c_fast = pymysql.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
            database=DB_NAME, charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=15, read_timeout=30, write_timeout=30,
        )
        try:
            with c_fast.cursor() as cur_s:
                cur_s.execute(
                    "SELECT MAX(snapshot_date) AS max_snap "
                    "FROM `MYWMS2023_ANALYTICS`.`ibl_onhand_cost_daily_summary`"
                )
                snap_row = cur_s.fetchone() or {}
                max_snap = snap_row.get('max_snap')
                if max_snap:
                    cur_s.execute(
                        f"SELECT parcode AS iprod, "
                        f"ROUND(SUM(CASE WHEN onhand_qty > 0 THEN onhand_qty ELSE 0 END), 2) AS positive_qty_balance_total, "
                        f"ROUND(SUM(CASE WHEN onhand_qty < 0 THEN ABS(onhand_qty) ELSE 0 END), 2) AS negative_qty_balance_total, "
                        f"COALESCE("
                        f"  ROUND(SUM(CASE WHEN onhand_qty > 0 THEN onhand_cost ELSE 0 END) "
                        f"        / NULLIF(SUM(CASE WHEN onhand_qty > 0 THEN onhand_qty ELSE 0 END), 0), 2), "
                        f"  ROUND(MAX(unit_cost), 2), 0"
                        f") AS unit_cost "
                        f"FROM `MYWMS2023_ANALYTICS`.`ibl_onhand_cost_daily` "
                        f"WHERE snapshot_date = %s AND locno = 'stock' "
                        f"  AND whsno NOT IN ('901', '999') AND parcode IN ({placeholders}) "
                        f"GROUP BY parcode",
                        [max_snap, *iprods],
                    )
                    rows = cur_s.fetchall()
                    if rows:
                        for r in rows:
                            out[r['iprod']] = r
                        print(f"  loaded stock for {len(out)}/{len(iprods)} SKUs from ibl_onhand_cost_daily (snapshot={max_snap})")
                        return out
        finally:
            c_fast.close()
    except Exception as e:
        print(f"  [warn] primary stock source ibl_onhand_cost_daily unavailable ({e}); trying product_stock_summary...")

    try:
        c_pss = pymysql.connect(
            host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
            database=DB_NAME, charset='utf8mb4', cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=15, read_timeout=15, write_timeout=15,
        )
        try:
            with c_pss.cursor() as cur_p:
                cur_p.execute(
                    f"SELECT /*+ MAX_EXECUTION_TIME(14000) */ "
                    f"iprod, positive_qty_balance_total, negative_qty_balance_total, unit_cost "
                    f"FROM product_stock_summary WHERE iprod IN ({placeholders})",
                    iprods,
                )
                rows = cur_p.fetchall()
                if rows:
                    for r in rows:
                        out[r['iprod']] = r
                    print(f"  loaded stock for {len(out)}/{len(iprods)} SKUs from product_stock_summary")
                    return out
                print("  [warn] product_stock_summary returned 0 rows (mid-ETL rebuild); falling back to cached HTML stock")
        finally:
            c_pss.close()
    except Exception as e:
        print(f"  [warn] product_stock_summary locked/timed out ({e}); falling back to cached HTML stock")

    if os.path.exists('index.html'):
        try:
            prev_html = open('index.html', encoding='utf-8').read()
            m_prev = re.search(r'<script id="dashboard-data" type="application/json">(.*?)</script>', prev_html, re.S)
            if m_prev and m_prev.group(1).strip():
                prev_data = json.loads(m_prev.group(1))
                for p in prev_data.get('products', []):
                    ip = p.get('iprod')
                    if ip:
                        oh = float(p.get('onhand', 0) or 0)
                        out[ip] = {
                            'iprod': ip,
                            'positive_qty_balance_total': max(oh, 0.0),
                            'negative_qty_balance_total': abs(min(oh, 0.0)),
                            'unit_cost': float(p.get('unit_cost', 0) or 0),
                        }
                if out:
                    print(f"  preserved cached stock for {len(out)} SKUs from existing index.html")
        except Exception as e:
            print(f"  [warn] could not parse fallback stock from index.html: {e}")
    return out


iprod_list = list(prod_desc.keys())
stock = load_stock_resilient(iprod_list)

for ym in to_query:
    start, end = month_bounds(ym)
    print(f"  querying {ym} live...")

    cur = run(
        f"SELECT f.iprod, SUM(f.net_qty) qty, SUM(f.net_sales_amt) sales "
        f"FROM fact_sales f INNER JOIN dim_product p ON p.iprod=f.iprod AND {PRODUCT_FILTER_SQL} "
        f"WHERE f.sodate >= %s AND f.sodate < %s GROUP BY f.iprod",
        (start, end),
    )
    for r in cur.fetchall():
        prod_monthly.setdefault(r['iprod'], {})[ym] = {
            'qty': float(r['qty'] or 0), 'sales': round(float(r['sales'] or 0), 2)
        }

    cur = run(
        f"SELECT f.sotowhs, SUM(f.net_qty) qty, SUM(f.net_sales_amt) sales, COUNT(DISTINCT f.sono) bills "
        f"FROM fact_sales f INNER JOIN dim_product p ON p.iprod=f.iprod AND {PRODUCT_FILTER_SQL} "
        f"WHERE f.sodate >= %s AND f.sodate < %s GROUP BY f.sotowhs",
        (start, end),
    )
    m_qty = m_sales = 0.0
    for r in cur.fetchall():
        code = r['sotowhs']
        branch_monthly.setdefault(code, {})[ym] = {
            'qty': float(r['qty'] or 0), 'sales': round(float(r['sales'] or 0), 2)
        }
        branch_bills.setdefault(code, {})[ym] = r['bills']
        m_qty += float(r['qty'] or 0)
        m_sales += float(r['sales'] or 0)

    cur = run(
        f"SELECT COUNT(DISTINCT f.sono) bills FROM fact_sales f "
        f"INNER JOIN dim_product p ON p.iprod=f.iprod AND {PRODUCT_FILTER_SQL} "
        f"WHERE f.sodate >= %s AND f.sodate < %s",
        (start, end),
    )
    m_bills = cur.fetchone()['bills']
    monthly_totals[ym] = {'qty': round(m_qty, 2), 'sales': round(m_sales, 2), 'bills': m_bills}

    if ym == latest_ym:
        # actual last date with sales data inside the latest (usually still-open) month —
        # this is what the dashboard should say it's "up to date", not a hand-typed date.
        cur = run(
            f"SELECT MAX(f.sodate) AS max_date FROM fact_sales f "
            f"INNER JOIN dim_product p ON p.iprod=f.iprod AND {PRODUCT_FILTER_SQL} "
            f"WHERE f.sodate >= %s AND f.sodate < %s",
            (start, end),
        )
        row = cur.fetchone()
        if row and row.get('max_date'):
            as_of_date = row['max_date'].strftime('%Y-%m-%d')

conn.close()

# ---- merge freshly-queried months with archived months ----
for ym in months:
    if ym in monthly_totals:
        continue  # freshly queried this run
    if ym in archive['monthly_totals']:
        monthly_totals[ym] = archive['monthly_totals'][ym]
        for iprod, m in archive['prod_monthly'].items():
            if ym in m:
                prod_monthly.setdefault(iprod, {})[ym] = m[ym]
        for code, m in archive['branch_monthly'].items():
            if ym in m:
                branch_monthly.setdefault(code, {})[ym] = m[ym]
        for code, m in archive['branch_bills'].items():
            if ym in m:
                branch_bills.setdefault(code, {})[ym] = m[ym]

missing = [ym for ym in months if ym not in monthly_totals]
if missing:
    print(f"  [warn] months missing after merge (no archive, not queried): {missing}")

# ---- promote newly-settled months (queried this run but older than the fresh window) into the archive ----
newly_archived = [ym for ym in to_query if ym not in fresh_set]
if newly_archived:
    for ym in newly_archived:
        archive['monthly_totals'][ym] = monthly_totals[ym]
    for iprod, m in prod_monthly.items():
        for ym in newly_archived:
            if ym in m:
                archive['prod_monthly'].setdefault(iprod, {})[ym] = m[ym]
    for code, m in branch_monthly.items():
        for ym in newly_archived:
            if ym in m:
                archive['branch_monthly'].setdefault(code, {})[ym] = m[ym]
    for code, m in branch_bills.items():
        for ym in newly_archived:
            if ym in m:
                archive['branch_bills'].setdefault(code, {})[ym] = m[ym]
    with open(ARCHIVE_FILE, 'w', encoding='utf-8') as f:
        json.dump(archive, f, ensure_ascii=False, separators=(',', ':'))
    print(f"  archived {len(newly_archived)} newly-closed month(s): {newly_archived}")

products = []
for iprod, idesc in prod_desc.items():
    m = prod_monthly.get(iprod, {})
    qty_ytd = round(sum(v['qty'] for v in m.values()), 2)
    sales_ytd = round(sum(v['sales'] for v in m.values()), 2)
    s = stock.get(iprod, {})
    onhand = float(s.get('positive_qty_balance_total', 0) or 0) - float(s.get('negative_qty_balance_total', 0) or 0)
    unit_cost = float(s.get('unit_cost', 0) or 0)
    cover = round(onhand / (qty_ytd / n_months), 2) if qty_ytd else None
    latest = m.get(latest_ym, {})
    products.append({
        'iprod': iprod, 'idesc': idesc,
        'qty_jul': latest.get('qty', 0), 'sales_jul': latest.get('sales', 0),
        'qty_ytd': qty_ytd, 'sales_ytd': sales_ytd,
        'onhand': onhand, 'unit_cost': unit_cost, 'cover_months': cover,
        'monthly': m,
    })

branches = []
for code, m in branch_monthly.items():
    meta = branch_meta.get(code)
    if not meta or not meta.get('name'):
        continue  # unmapped / non-retail channel code — drop
    qty_ytd = round(sum(v['qty'] for v in m.values()), 2)
    sales_ytd = round(sum(v['sales'] for v in m.values()), 2)
    bills_ytd = sum(branch_bills.get(code, {}).values())
    latest = m.get(latest_ym, {})
    branches.append({
        'code': code, 'name': meta['name'], 'dm': meta['dm'], 'dm_code': meta['dm_code'],
        'rm': meta['rm'], 'rm_code': meta['rm_code'],
        'qty_jul': latest.get('qty', 0), 'sales_jul': latest.get('sales', 0),
        'qty_ytd': qty_ytd, 'sales_ytd': sales_ytd, 'bills_ytd': bills_ytd,
        'monthly': m,
    })

dm_roll, rm_roll = {}, {}
for b in branches:
    dk = (b['dm_code'], b['dm'])
    d = dm_roll.setdefault(dk, {'dm_code': b['dm_code'], 'dm': b['dm'], 'qty_jul': 0, 'sales_jul': 0, 'qty_ytd': 0, 'sales_ytd': 0})
    d['qty_jul'] += b['qty_jul']; d['sales_jul'] += b['sales_jul']
    d['qty_ytd'] += b['qty_ytd']; d['sales_ytd'] += b['sales_ytd']
    rk = (b['rm_code'], b['rm'])
    r = rm_roll.setdefault(rk, {'rm_code': b['rm_code'], 'rm': b['rm'], 'qty_jul': 0, 'sales_jul': 0, 'qty_ytd': 0, 'sales_ytd': 0})
    r['qty_jul'] += b['qty_jul']; r['sales_jul'] += b['sales_jul']
    r['qty_ytd'] += b['qty_ytd']; r['sales_ytd'] += b['sales_ytd']

for r in list(dm_roll.values()) + list(rm_roll.values()):
    for k in ('qty_jul', 'sales_jul', 'qty_ytd', 'sales_ytd'):
        r[k] = round(r[k], 2)

data = {
    'monthly': [{'ym': ym, **monthly_totals.get(ym, {'qty': 0, 'sales': 0, 'bills': 0})} for ym in months],
    'products': products,
    'branches': branches,
    'dm': list(dm_roll.values()),
    'rm': list(rm_roll.values()),
    'as_of': as_of_date,
}

compact = json.dumps(data, ensure_ascii=False, separators=(',', ':'))

pattern = re.compile(r'(<script id="dashboard-data" type="application/json">)(.*?)(</script>)', re.S)
tpl = open('index.html', encoding='utf-8').read()

# ---- one-time patches: make the hand-typed "current month" bits compute themselves ----
PATCHES = [
    (
        "function renderKPI() {\n  const monthly = DATA.monthly;\n  const jul26 = monthly.find(m => m.ym === '2026-07');\n  const jul25 = monthly.find(m => m.ym === '2025-07');",
        "function renderKPI() {\n  const monthly = DATA.monthly;\n  const THM = ['ม.ค.','ก.พ.','มี.ค.','เม.ย.','พ.ค.','มิ.ย.','ก.ค.','ส.ค.','ก.ย.','ต.ค.','พ.ย.','ธ.ค.'];\n  const thFull = ym => ym ? THM[+ym.slice(5,7)-1] + ' ' + (+ym.slice(0,4)+543) : '';\n  const thShort = ym => ym ? THM[+ym.slice(5,7)-1] + String(+ym.slice(0,4)+543).slice(-2) : '';\n  const latestYm = monthly.length ? monthly[monthly.length-1].ym : null;\n  const prevYm = latestYm ? (parseInt(latestYm.slice(0,4))-1) + latestYm.slice(4) : null;\n  const jul26 = monthly.find(m => m.ym === latestYm);\n  const jul25 = monthly.find(m => m.ym === prevYm);",
    ),
    (
        "{label:'📅 ยอดขาย ก.ค. 2569 (ถึง 15 ก.ค.)', value: '฿'+fmtBaht(jul26.sales), sub: 'จำนวน '+fmtNum(jul26.qty)+' ชิ้น'},",
        "{label:'📅 ยอดขาย ' + thFull(latestYm) + (DATA.as_of ? ' (ถึง ' + parseInt(DATA.as_of.slice(8,10)) + ' ' + THM[+DATA.as_of.slice(5,7)-1] + ')' : ''), value: '฿'+fmtBaht(jul26.sales), sub: 'จำนวน '+fmtNum(jul26.qty)+' ชิ้น'},",
    ),
    (
        "{label:'📈 ยอดขายสะสม ม.ค.68–ก.ค.69', value: '฿'+fmtBaht(ytdSales), sub: 'จำนวน '+fmtNum(ytdQty)+' ชิ้น'},",
        "{label:'📈 ยอดขายสะสม ' + thShort(monthly[0] && monthly[0].ym) + '–' + thShort(latestYm), value: '฿'+fmtBaht(ytdSales), sub: 'จำนวน '+fmtNum(ytdQty)+' ชิ้น'},",
    ),
    (
        "{label:'🚀 % Growth YoY (ก.ค. เทียบ ก.ค.)', value: growth!==null ? (growth>=0?'+':'')+fmtNum(growth,1)+'%' : '-', sub:'ก.ค.68 = ฿'+fmtBaht(jul25?jul25.sales:0), cls: growth>=0?'growth-pos':'growth-neg'},",
        "{label:'🚀 % Growth YoY (' + thFull(latestYm).split(' ')[0] + ' เทียบปีก่อน)', value: growth!==null ? (growth>=0?'+':'')+fmtNum(growth,1)+'%' : '-', sub: thShort(prevYm)+' = ฿'+fmtBaht(jul25?jul25.sales:0), cls: growth>=0?'growth-pos':'growth-neg'},",
    ),
    (
        '<div class="note">หมายเหตุ: ยอดเดือน ก.ค. 2569 เป็นข้อมูลถึงวันที่ 20 ก.ค. เท่านั้น (ครึ่งเดือน) ไม่ควรเทียบตรงกับเดือนเต็ม</div>',
        '<div class="note" id="trendNote"></div>',
    ),
    (
        "document.getElementById('subtitle').textContent = 'ข้อมูลจริงจาก fact_sales x dim_product (กลุ่ม 08015 เสื้อผ้า) x dim_branch | อัปเดตข้อมูลถึง 20-07-2026';\n}",
        "document.getElementById('subtitle').textContent = 'ข้อมูลจริงจาก fact_sales x dim_product (กลุ่ม 08015 เสื้อผ้า) x dim_branch | อัปเดตข้อมูลถึง ' + (DATA.as_of ? DATA.as_of.slice(8,10)+'-'+DATA.as_of.slice(5,7)+'-'+DATA.as_of.slice(0,4) : '-');\n  const noteEl = document.getElementById('trendNote');\n  if (noteEl && DATA.as_of && latestYm) {\n    const asOfDay = parseInt(DATA.as_of.slice(8,10));\n    const daysInMonth = new Date(+latestYm.slice(0,4), +latestYm.slice(5,7), 0).getDate();\n    noteEl.textContent = asOfDay < daysInMonth\n      ? 'หมายเหตุ: ยอดเดือน ' + thFull(latestYm) + ' เป็นข้อมูลถึงวันที่ ' + asOfDay + ' ' + THM[+latestYm.slice(5,7)-1] + ' เท่านั้น (ยังไม่ครบเดือน) ไม่ควรเทียบตรงกับเดือนเต็ม'\n      : '';\n  }\n}",
    ),
]

patched_count = 0
for old, new in PATCHES:
    if old in tpl:
        tpl = tpl.replace(old, new, 1)
        patched_count += 1
print(f"  applied {patched_count}/{len(PATCHES)} template patch(es) (0 is normal once already patched)")

m = pattern.search(tpl)
assert m, 'dashboard-data script tag not found in index.html'
final = pattern.sub(lambda mo: mo.group(1) + compact + mo.group(3), tpl, count=1)

open('index.html', 'w', encoding='utf-8').write(final)
open(DASHBOARD_FILE, 'w', encoding='utf-8').write(final)

print(f"Refreshed {len(products)} products, {len(branches)} branches, "
      f"{len(months)} months ({months[0]}..{months[-1]}). Queried live: {to_query}")
print(f"YTD sales check: products={sum(p['sales_ytd'] for p in products):.2f} "
      f"monthly_series={sum(x['sales'] for x in data['monthly']):.2f}")
print(f"as_of (latest sodate found in {latest_ym}): {as_of_date}")
