"""Finish (or refresh) the NIFTY 500 financial harvest. Resumable and idempotent.

Reads whatever is already on disk, works out which symbols are still missing, fetches
only those, then consolidates everything into a flat JSON array and a CSV.

Safe to run repeatedly: each run closes the gap and re-consolidates. If it is killed
part-way, the next run picks up from where the JSONL got to.

Seeded into the script library so it can be re-run with no agent and no LLM:

    curl -X POST http://scraper-mcp:8000/scripts/nifty500_financials/run \
         -H 'Content-Type: application/json' -d '{"params":{"max_new":500}}'

params (all optional):
    index        nifty50 | nifty100 | nifty200 | nifty500 (default nifty500)
    max_new      most symbols to fetch this run          (default 500)
    workers      concurrency                             (default 3)
    annual_years annual columns to keep                  (default 3)
    quarters     quarterly columns to keep               (default 4)
    outdir       output directory under /app/datasets    (default nifty500_financial_picture)
"""
import csv
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from lxml import html as LH
from scrapling import Fetcher

P = mcp_params({})                                    # noqa: F821 - injected helper
MAX_NEW = int(P.get("max_new", 500))
WORKERS = max(1, min(int(P.get("workers", 3)), 6))    # politeness ceiling
ANNUAL_YEARS = int(P.get("annual_years", 3))
QUARTERS = int(P.get("quarters", 4))

# Any NSE index, so the same script serves a 50-stock smoke test and a 500-stock
# harvest. This is what mcp_params is for — one proven script, different inputs.
INDEX = str(P.get("index", "nifty500")).lower().replace(" ", "")
UNIVERSE_URL = "https://archives.nseindia.com/content/indices/ind_%slist.csv" % INDEX

OUT = os.path.join("/app/datasets", str(P.get("outdir", "%s_financial_picture" % INDEX)))
os.makedirs(OUT, exist_ok=True)
# The existing 500-run wrote this exact filename, so keep it for nifty500 and the
# top-up finds its own prior work.
JSONL = os.path.join(OUT, ("nifty500_financial_picture_companies.jsonl"
                           if INDEX == "nifty500" else "%s_companies.jsonl" % INDEX))
FLAT_JSON = os.path.join(OUT, "%s_flat.json" % INDEX)     # what a workflow fetches
DEEP_JSON = os.path.join(OUT, "%s_deep.json" % INDEX)     # the archive
CSV_PATH = os.path.join(OUT, "%s_summary.csv" % INDEX)

SYMBOL_KEYS = ("symbol", "Symbol", "sym", "ticker", "nse_symbol", "code")


def fetch(url, tries=4):
    last = None
    for i in range(tries):
        try:
            r = Fetcher.get(url, timeout=30, stealthy_headers=True, follow_redirects=True)
            if r.status == 200:
                b = r.body
                return b.decode("utf-8", errors="ignore") if isinstance(b, bytes) else str(b)
            last = "HTTP %s" % r.status
            if r.status == 429:                       # rate limited: wait properly
                time.sleep((5, 15, 35)[min(i, 2)] + random.uniform(0, 3))
                continue
        except Exception as exc:
            last = repr(exc)[:120]
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(last or "unknown")


# ── what is already done ────────────────────────────────────────────────────
def symbol_of(rec):
    for k in SYMBOL_KEYS:
        if rec.get(k):
            return str(rec[k]).strip().upper()
    return None


def is_usable(rec):
    """Does this record actually carry financials THIS script can flatten?

    "Symbol is present" is not good enough. A previous run written by a different
    script stored its financials under other key names, so 260 records looked done,
    were skipped, and then flattened to empty rows — 500 rows of which only 240 had
    any numbers. Judge a record by whether the fields we read are there.
    """
    tables = rec.get("tables") or {}
    return bool(rec.get("top_ratios")) and bool(tables.get("profit-loss"))


existing, done, unusable = [], set(), 0
if os.path.exists(JSONL):
    with open(JSONL, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            sym = symbol_of(rec)
            if is_usable(rec):
                existing.append(rec)
                if sym:
                    done.add(sym)
            elif sym:
                unusable += 1        # will be re-fetched with the right parser

# ── the universe: NSE's own published constituent list ──────────────────────
# screener.in's robots.txt disallows "?page=", so its 216-page company list is off
# limits. Individual /company/<SYMBOL>/ pages are permitted, and NSE publishes the
# constituents itself — one allowed request instead of 216 disallowed ones.
csv_text = fetch(UNIVERSE_URL)
universe = []
for line in [l for l in csv_text.splitlines() if l.strip()][1:]:
    parts = [p.strip().strip('"') for p in line.split(",")]
    if len(parts) >= 5:
        universe.append({"company_name": parts[0], "industry": parts[1],
                         "symbol": parts[2], "series": parts[3], "isin": parts[4]})

missing = [m for m in universe if m["symbol"].strip().upper() not in done][:MAX_NEW]

# ── parsing ─────────────────────────────────────────────────────────────────
KEEP = {"quarters": QUARTERS, "profit-loss": ANNUAL_YEARS, "balance-sheet": ANNUAL_YEARS,
        "cash-flow": ANNUAL_YEARS, "ratios": ANNUAL_YEARS, "shareholding": QUARTERS,
        "insights": ANNUAL_YEARS}


def cells(tr):
    return [" ".join(td.text_content().split()) for td in tr.cssselect("td, th")]


def parse_table(t, keep_last):
    heads = [" ".join(th.text_content().split()) for th in t.cssselect("thead th")]
    # rows are not always under <tbody> — screener's CAGR tables are not, and
    # selecting only "tbody tr" silently returned zero rows for them.
    body = t.cssselect("tbody tr") or t.cssselect("tr")
    rows = [r for r in (cells(tr) for tr in body) if r]
    if keep_last and len(heads) > keep_last + 1:
        idx = [0] + list(range(len(heads) - keep_last, len(heads)))
        heads = [heads[i] for i in idx]
        rows = [[r[i] if i < len(r) else "" for i in idx] for r in rows]
    return {"columns": heads, "rows": rows}


def scrape_company(meta):
    url = "https://www.screener.in/company/%s/" % meta["symbol"]
    rec = dict(meta)
    rec["url"] = url
    doc = LH.fromstring(fetch(url))

    top = {}
    for li in doc.cssselect("#top-ratios li"):
        n, v = li.cssselect(".name"), li.cssselect(".value")
        if n:
            top[" ".join(n[0].text_content().split())] = \
                " ".join(v[0].text_content().split()) if v else None
    rec["top_ratios"] = top

    about = doc.cssselect(".company-profile .about p")
    rec["about"] = " ".join(about[0].text_content().split())[:1200] if about else None
    rec["pros"] = [" ".join(li.text_content().split()) for li in doc.cssselect(".pros li")]
    rec["cons"] = [" ".join(li.text_content().split()) for li in doc.cssselect(".cons li")]

    tables, growth = {}, {}
    for sec in doc.cssselect("section[id]"):
        sid = sec.get("id")
        for t in sec.cssselect("table"):
            if "ranges-table" in (t.get("class") or ""):
                parsed = parse_table(t, None)
                th = t.cssselect("th")
                title = (" ".join(th[0].text_content().split()) if th
                         else (parsed["rows"][0][0] if parsed["rows"] else sid))
                if parsed["rows"] and parsed["rows"][0][:1] == [title]:
                    parsed["rows"] = parsed["rows"][1:]
                growth[title] = parsed
            elif sid in KEEP and sid not in tables:
                tables[sid] = parse_table(t, KEEP[sid])
    rec["tables"] = tables
    rec["growth"] = growth
    rec["sections_found"] = sorted(tables.keys())
    return rec


# ── harvest only what is missing ────────────────────────────────────────────
new, failed = [], []
t0 = time.time()
if missing:
    with open(JSONL, "a", encoding="utf-8") as sink:
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futs = {}
            for m in missing:
                futs[pool.submit(scrape_company, m)] = m
                time.sleep(0.35)                      # gentle ramp
            for fut in as_completed(futs):
                m = futs[fut]
                try:
                    rec = fut.result()
                    new.append(rec)
                    sink.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    sink.flush()                      # survive a kill mid-run
                except Exception as exc:
                    failed.append({"symbol": m["symbol"], "error": repr(exc)[:160]})

# Newer wins, so a re-fetched record replaces the unusable shell it was written over.
by_symbol = {}
for rec in existing + new:
    sym = symbol_of(rec) or id(rec)
    if sym not in by_symbol or is_usable(rec):
        by_symbol[sym] = rec
records = list(by_symbol.values())

# ── consolidate ─────────────────────────────────────────────────────────────
def num(s):
    if s is None:
        return None
    m = re.search(r"-?\d+\.?\d*", str(s).replace(",", ""))
    return float(m.group(0)) if m else None


def row_val(tbl, *prefixes):
    for row in (tbl or {}).get("rows") or []:
        label = (row[0] if row else "").rstrip("+ ").strip().lower()
        for p in prefixes:
            if label.startswith(p):
                vals = [v for v in row[1:] if v not in ("", None)]
                return vals[-1] if vals else None
    return None


def growth_val(g, table, period):
    for row in ((g or {}).get(table) or {}).get("rows") or []:
        if row and row[0].strip().lower().startswith(period):
            return row[-1] if len(row) > 1 else None
    return None


COLS = ["symbol", "company_name", "industry", "isin", "market_cap_cr", "cmp", "pe",
        "book_value", "div_yield_pct", "roce_pct", "roe_pct", "latest_sales_cr",
        "latest_net_profit_cr", "latest_eps", "opm_pct", "borrowings_cr", "reserves_cr",
        "total_assets_cr", "cfo_cr", "sales_cagr_3y", "profit_cagr_3y", "price_cagr_3y",
        "promoter_holding_pct", "url"]
flat = []
for r in records:
    t, tr, g = r.get("tables") or {}, r.get("top_ratios") or {}, r.get("growth") or {}
    pl, bs, cf, sh = (t.get("profit-loss"), t.get("balance-sheet"),
                      t.get("cash-flow"), t.get("shareholding"))
    sym = next((r.get(k) for k in SYMBOL_KEYS if r.get(k)), None)
    flat.append({
        "symbol": sym, "company_name": r.get("company_name"),
        "industry": r.get("industry"), "isin": r.get("isin"),
        "market_cap_cr": num(tr.get("Market Cap")), "cmp": num(tr.get("Current Price")),
        "pe": num(tr.get("Stock P/E")), "book_value": num(tr.get("Book Value")),
        "div_yield_pct": num(tr.get("Dividend Yield")), "roce_pct": num(tr.get("ROCE")),
        "roe_pct": num(tr.get("ROE")),
        "latest_sales_cr": num(row_val(pl, "sales", "revenue")),
        "latest_net_profit_cr": num(row_val(pl, "net profit")),
        "latest_eps": num(row_val(pl, "eps")),
        "opm_pct": num(row_val(pl, "opm", "financing margin")),
        "borrowings_cr": num(row_val(bs, "borrowings")),
        "reserves_cr": num(row_val(bs, "reserves")),
        "total_assets_cr": num(row_val(bs, "total assets")),
        "cfo_cr": num(row_val(cf, "cash from operating")),
        "sales_cagr_3y": num(growth_val(g, "Compounded Sales Growth", "3 years")),
        "profit_cagr_3y": num(growth_val(g, "Compounded Profit Growth", "3 years")),
        "price_cagr_3y": num(growth_val(g, "Stock Price CAGR", "3 years")),
        "promoter_holding_pct": num(row_val(sh, "promoter")),
        "url": r.get("url"),
    })

with open(DEEP_JSON, "w", encoding="utf-8") as f:
    json.dump(records, f, ensure_ascii=False)
# WRAPPED IN AN OBJECT, deliberately. A bare JSON array makes n8n's HTTP node split
# the response into one item per row, and a node downstream then runs once PER ITEM —
# 50 rows became 50 requests, each returning 50 rows, and three passes reached 125,000
# items and froze the machine. An object is always exactly one item, so that fan-out is
# impossible regardless of how the workflow is wired. The array is under "data".
with open(FLAT_JSON, "w", encoding="utf-8") as f:
    json.dump({"index": INDEX, "rows": len(flat),
               "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "data": flat}, f, ensure_ascii=False)
with open(CSV_PATH, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=COLS, extrasaction="ignore")
    w.writeheader()
    w.writerows(flat)

fill = {c: sum(1 for x in flat if x.get(c) is not None) for c in COLS}


def top(key, n=5, rev=True, where=None):
    xs = [x for x in flat if x.get(key) is not None and (where(x) if where else True)]
    xs.sort(key=lambda x: x[key], reverse=rev)
    return [{"symbol": x["symbol"], key: x[key]} for x in xs[:n]]


mcp_save({                                             # noqa: F821 - injected helper
    "index": INDEX,
    "universe_url": UNIVERSE_URL,
    "universe": len(universe),
    "already_had_usable": len(existing),
    "re_fetching_unusable": unusable,
    "fetched_this_run": len(new),
    "failed_this_run": len(failed),
    "failures": failed[:8],
    "total_now": len(records),
    "still_missing": max(0, len(universe) - len(records)),
    "complete": len(records) >= len(universe),
    "seconds": round(time.time() - t0, 1),
    "flat_json": FLAT_JSON,
    "fetch_flat": "/files/%s/%s" % (os.path.basename(OUT), os.path.basename(FLAT_JSON)),
    "flat_shape": "object with .data array (NOT a bare array — a bare array makes n8n "
                  "split it into one item per row and fan out)",
    "csv": CSV_PATH,
    "deep_json_mb": round(os.path.getsize(DEEP_JSON) / 1048576, 2),
    "fill_rates": fill,
    "biggest_by_mcap": top("market_cap_cr"),
    "highest_roce": top("roce_pct", where=lambda x: (x.get("market_cap_cr") or 0) > 5000),
    "fastest_profit_cagr_3y": top("profit_cagr_3y",
                                  where=lambda x: (x.get("market_cap_cr") or 0) > 5000),
    "cheapest_pe": top("pe", rev=False,
                       where=lambda x: (x.get("pe") or 0) > 0
                       and (x.get("latest_net_profit_cr") or 0) > 0
                       and (x.get("market_cap_cr") or 0) > 10000),
    "usable_rows": sum(1 for r in records if is_usable(r)),
    "note": "Resumable — run again to close any remaining gap. still_missing tells you "
            "whether another pass is needed. usable_rows is the number that actually "
            "carry financials; compare it against total_now.",
})
