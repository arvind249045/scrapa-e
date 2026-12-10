"""GeM tender listener with a full-state ledger.

state/ledger.csv holds every GeM bid seen: the full listing row (the same columns as
a full harvest) plus first_seen, last_seen and status (open, closed or withdrawn). It
is the complete current state, downloadable in one GET from
/files/govt-tenders/gem/state/ledger.csv.

First run (no v3 ledger): crawl every listing page in parallel and write the whole
state, only once the crawl is complete. Later runs: read the listing newest-first and
stop after `stop_after_seen_pages` pages with nothing new, so a run costs a handful of
requests. Every `full_sweep_hours` (default 168, so weekly) a full crawl reconciles the
ledger: every row is refreshed and open bids that vanished from the listing are marked
withdrawn. Status also follows end_date on every run, so a bid past its deadline is
closed without waiting for a sweep.

Each run returns the bids new in that run (new_bids_latest.csv and inline new_rows).
Pass `since` (an ISO timestamp, such as the `as_of` of your previous call) to get every
bid first seen after it instead, so several consumers can share one ledger without
taking each other's rows. A file lock serialises concurrent runs.
"""
import csv
import fcntl
import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

P = mcp_params({})
STOP_AFTER = int(P.get("stop_after_seen_pages", 3))
MAX_PAGES_PARAM = P.get("max_pages")  # caps both modes; only for tests
WORKERS = int(P.get("workers", 6))
MIN_COVERAGE = float(P.get("min_coverage", 0.98))
FULL_SWEEP_HOURS = float(P.get("full_sweep_hours", 168))
FORCE_FULL = bool(P.get("full_sweep", False))
RETENTION_DAYS = int(P.get("retention_days", 60))
INLINE_LIMIT = int(P.get("inline_limit", 200))
SINCE = P.get("since")
OUT = P.get("out_dir", "/app/datasets/govt-tenders/gem")
STATE = os.path.join(OUT, "state")
os.makedirs(STATE, exist_ok=True)
LEDGER = os.path.join(STATE, "ledger.csv")
META = os.path.join(STATE, "meta.json")
LOCK = os.path.join(STATE, ".lock")
LEGACY = [os.path.join(STATE, "seen_bids.json")]
NEW_CSV = os.path.join(OUT, "new_bids_latest.csv")
VERSION = 3
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")

BASE = "https://bidplus.gem.gov.in"
SORT = "Bid-Start-Date-Latest"
SECOND_SORT = "Bid-End-Date-Oldest"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
FIELDS = ["source", "bid_number", "bid_id", "type", "parent_bid_number", "items", "quantity",
          "ministry", "department", "start_date", "end_date", "high_value", "rate_contract",
          "global_tendering", "url"]
LEDGER_FIELDS = FIELDS + ["first_seen", "last_seen", "status"]
state = {}
lock = threading.Lock()


def ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ---- One run at a time per ledger ----------------------------------------------------
lock_fh = open(LOCK, "w")
waited = 0
while True:
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if waited >= 900:
            raise RuntimeError("another run of this listener still holds the lock after 15 minutes")
        time.sleep(5)
        waited += 5


def first(d, k):
    v = d.get(k)
    return v[0] if isinstance(v, list) and v else v


def flatten(d):
    num = first(d, "b_bid_number") or ""
    bid = first(d, "b_id") or d.get("id")
    is_ra = "/R/" in num
    return {
        "source": "GeM", "bid_number": num, "bid_id": str(bid),
        "type": "Reverse Auction" if is_ra else "Bid",
        "parent_bid_number": first(d, "b_bid_number_parent") or "",
        "items": first(d, "bd_category_name") or first(d, "b_category_name") or "",
        "quantity": first(d, "b_total_quantity"),
        "ministry": first(d, "ba_official_details_minName") or "",
        "department": first(d, "ba_official_details_deptName") or "",
        "start_date": first(d, "final_start_date_sort"),
        "end_date": first(d, "final_end_date_sort"),
        "high_value": first(d, "is_high_value"),
        "rate_contract": first(d, "is_rc_bid"),
        "global_tendering": first(d, "ba_is_global_tendering"),
        "url": (f"{BASE}/showradocumentPdf/{bid}" if is_ra else f"{BASE}/showbidDocument/{bid}"),
    }


def refresh_session():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    html = s.get(BASE + "/all-bids", timeout=60).text
    m = re.search(r"csrf_bd_gem_nk['\"]?\s*[:=,]\s*['\"]([0-9a-f]{16,})", html)
    state["s"] = s
    state["token"] = m.group(1) if m else s.cookies.get("csrf_gem_cookie", "")


def post(page, sort=SORT):
    payload = {"page": page, "param": {"searchBid": "", "searchType": "fullText"},
               "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                          "byEndDate": {"from": "", "to": ""}, "sort": sort}}
    r = state["s"].post(BASE + "/all-bids-data",
                        data={"payload": json.dumps(payload), "csrf_bd_gem_nk": state["token"]},
                        headers={"X-Requested-With": "XMLHttpRequest", "Referer": BASE + "/all-bids"},
                        timeout=60)
    r.raise_for_status()
    return r.json()["response"]["response"]


def fetch_docs(page, sort=SORT):
    """One listing page with retries; None if it kept failing."""
    for attempt in range(5):
        try:
            return post(page, sort)
        except Exception:
            time.sleep(2 * (attempt + 1))
            if attempt >= 1:
                with lock:
                    try:
                        refresh_session()
                    except Exception:
                        pass
    return None


# ---- Load state -------------------------------------------------------------------------
meta = {}
if os.path.exists(META):
    with open(META, encoding="utf-8") as fh:
        meta = json.load(fh)
ledger = {}
if meta.get("version") == VERSION and os.path.exists(LEDGER):
    with open(LEDGER, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            ledger[row["bid_id"]] = row
first_run = not ledger
last_sweep = ts(meta.get("last_full_sweep"))
full = (first_run or FORCE_FULL or last_sweep is None
        or NOW - last_sweep >= timedelta(hours=FULL_SWEEP_HOURS))

for attempt in range(6):
    try:
        refresh_session()
        break
    except Exception:
        if attempt == 5:
            raise
        time.sleep(10 * (attempt + 1))

new_keys = []


def upsert(row):
    key = row["bid_id"]
    prev = ledger.get(key)
    if prev is None:
        ledger[key] = {**row, "first_seen": FETCHED_AT, "last_seen": FETCHED_AT, "status": "open"}
        new_keys.append(key)
    else:
        prev.update(row)
        prev["last_seen"] = FETCHED_AT
        prev["status"] = "open"


failed_pages, pages_scanned, coverage = [], 0, None
if full:
    # ---- Full crawl: the first run, or the weekly reconcile --------------------------
    head = fetch_docs(1)
    if head is None:
        raise RuntimeError("could not read the first GeM listing page")
    expected = head["numFound"]
    pages = math.ceil(expected / 10)
    if MAX_PAGES_PARAM:
        pages = min(pages, int(MAX_PAGES_PARAM))
        expected = min(expected, pages * 10)
    found = {}
    for sort in (SORT, SECOND_SORT):
        failed_pages = []
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for page, resp in ex.map(lambda p, sort=sort: (p, fetch_docs(p, sort)), range(1, pages + 1)):
                if resp is None:
                    failed_pages.append(page)
                    continue
                for d in resp["docs"]:
                    row = flatten(d)
                    found[row["bid_id"]] = row
        pages_scanned += pages
        if len(found) >= MIN_COVERAGE * expected:
            failed_pages = []  # coverage reached; gaps from pages shifting mid-crawl are filled
            break
    coverage = len(found) / expected if expected else 0.0
    complete = coverage >= MIN_COVERAGE
    for row in found.values():
        upsert(row)
    if complete:
        if not MAX_PAGES_PARAM:
            for key, row in ledger.items():
                if key not in found and row.get("status") == "open":
                    row["status"] = "withdrawn"
        meta["last_full_sweep"] = FETCHED_AT
    stopped_because = "first_run_full_crawl" if first_run else "full_sweep"
else:
    # ---- Incremental: newest-first until nothing new turns up --------------------------
    max_pages = int(MAX_PAGES_PARAM or 400)
    seen_streak, page, stopped_because = 0, 1, "max_pages"
    while page <= max_pages:
        resp = fetch_docs(page)
        if resp is None:
            failed_pages.append(page)
            page += 1
            continue
        pages_scanned += 1
        docs = resp["docs"]
        if not docs:
            stopped_because = "end_of_listing"
            break
        before = len(new_keys)
        for d in docs:
            upsert(flatten(d))
        seen_streak = 0 if len(new_keys) > before else seen_streak + 1
        if seen_streak >= STOP_AFTER:
            stopped_because = f"{STOP_AFTER}_pages_with_nothing_new"
            break
        page += 1
    complete = not failed_pages

# ---- Status and retention ---------------------------------------------------------------
cutoff = NOW - timedelta(days=RETENTION_DAYS)
for key in list(ledger):
    row = ledger[key]
    end = ts(row.get("end_date"))
    if end and end < NOW:
        row["status"] = "closed"
    ref = end if row["status"] == "closed" else ts(row.get("last_seen"))
    if row["status"] != "open" and ref and ref < cutoff:
        del ledger[key]

# ---- Persist: a first-run crawl writes state only when complete --------------------------
ledger_written = False
if complete or not first_run:
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(ledger.values())
    os.replace(tmp, LEDGER)
    meta.update(version=VERSION, updated_at=FETCHED_AT, rows=len(ledger),
                open_rows=sum(1 for r in ledger.values() if r["status"] == "open"))
    with open(META + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    os.replace(META + ".tmp", META)
    for legacy in LEGACY:
        if os.path.exists(legacy):
            os.remove(legacy)
    ledger_written = True

# ---- Emit: this run's new bids, or everything first seen since `since` -------------------
if SINCE:
    since_t = ts(SINCE)
    out_rows = [r for r in ledger.values() if since_t is None or (ts(r.get("first_seen")) or NOW) > since_t]
else:
    out_rows = [ledger[k] for k in new_keys if k in ledger]
with open(NEW_CSV, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(out_rows)

mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(out_rows),
    "artifacts": [NEW_CSV] + ([LEDGER, META] if ledger_written else []),
    "scope": {"discovered": pages_scanned + len(failed_pages), "processed": pages_scanned,
              "failed": len(failed_pages)},
    "mode": "first_run_full_crawl" if first_run else ("full_sweep" if full else "incremental"),
    "as_of": FETCHED_AT,
    "since": SINCE,
    "new_count": len(new_keys),
    "returned_count": len(out_rows),
    "pages_scanned": pages_scanned,
    "stopped_because": stopped_because,
    "coverage": round(coverage, 4) if coverage is not None else None,
    "ledger_rows": len(ledger),
    "ledger_open_rows": sum(1 for r in ledger.values() if r["status"] == "open"),
    "ledger_written": ledger_written,
    "ledger_url": LEDGER.replace("/app/datasets/", "/files/"),
    "new_rows": out_rows[:INLINE_LIMIT],
    "download": [NEW_CSV.replace("/app/datasets/", "/files/")],
})
