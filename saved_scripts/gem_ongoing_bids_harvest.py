"""Harvest every ongoing bid on GeM (bidplus.gem.gov.in/all-bids) into one CSV.

Reads GeM's own listing API (POST /all-bids-data, 10 bids per page). Bids move
between pages while a crawl runs, so one sort order misses some; if coverage is
short after the first pass, a second sort order fills the gap and the passes are
merged by bid id. Every page is checkpointed as flattened rows, so a rerun with the
same run_id resumes instead of starting over.

Built for a small volume: by default only gem_ongoing_bids_latest.csv is kept, and
the run's checkpoints are deleted once it completes. keep_history, write_json and
keep_checkpoints turn the extra copies back on.
"""
import csv
import glob
import json
import math
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests

P = mcp_params({})
WORKERS = int(P.get("workers", 6))
SORTS = P.get("sorts") or ["Bid-Start-Date-Latest", "Bid-End-Date-Oldest"]
MIN_COVERAGE = float(P.get("min_coverage", 0.98))
MAX_PAGES = int(P.get("max_pages", 0))  # 0 = every page; set only for quick tests
KEEP_HISTORY = bool(P.get("keep_history", False))
WRITE_JSON = bool(P.get("write_json", False))
KEEP_CHECKPOINTS = bool(P.get("keep_checkpoints", False))
OUT = P.get("out_dir", "/app/datasets/govt-tenders/gem")
RUN_ID = P.get("run_id") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
RUN_DIR = os.path.join(OUT, "runs", RUN_ID)
os.makedirs(RUN_DIR, exist_ok=True)
FETCHED_AT = datetime.now(timezone.utc).isoformat()

BASE = "https://bidplus.gem.gov.in"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
lock = threading.Lock()
state = {}


def first(d, k):
    v = d.get(k)
    return v[0] if isinstance(v, list) and v else v


def flatten(d):
    num = first(d, "b_bid_number") or ""
    bid = first(d, "b_id")
    is_ra = "/R/" in num
    return {
        "id": d["id"], "source": "GeM", "bid_number": num, "bid_id": bid,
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


def post(page, sort):
    payload = {"page": page, "param": {"searchBid": "", "searchType": "fullText"},
               "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                          "byEndDate": {"from": "", "to": ""}, "sort": sort}}
    r = state["s"].post(BASE + "/all-bids-data",
                        data={"payload": json.dumps(payload), "csrf_bd_gem_nk": state["token"]},
                        headers={"X-Requested-With": "XMLHttpRequest", "Referer": BASE + "/all-bids"},
                        timeout=60)
    r.raise_for_status()
    return r.json()["response"]["response"]


def ckpt_path(sort):
    return os.path.join(RUN_DIR, f"pages_{sort}.jsonl")


def load_ckpt(sort):
    """{page: [flattened rows]}. Also reads older checkpoints that stored raw docs."""
    done = {}
    path = ckpt_path(sort)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                    rows = rec.get("rows")
                    if rows is None:
                        rows = [flatten(d) for d in rec.get("docs", [])]
                    done[rec["page"]] = rows
                except Exception:
                    pass
    return done


def unique_ids(sorts):
    ids = set()
    for sort in sorts:
        for rows in load_ckpt(sort).values():
            ids.update(r["id"] for r in rows)
    return ids


# Discovery gets its own retries: through a phone exit node the first connection can
# fail transiently ("Tunnel connection failed: 500"), and that must not kill the run.
num_found = None
for attempt in range(6):
    try:
        refresh_session()
        num_found = post(1, SORTS[0])["numFound"]
        break
    except Exception:
        if attempt == 5:
            raise
        time.sleep(10 * (attempt + 1))
pages = math.ceil(num_found / 10)
if MAX_PAGES:
    pages = min(pages, MAX_PAGES)
expected = min(num_found, pages * 10)

sorts_used, failed_pages = [], []
for sort in SORTS:
    done = load_ckpt(sort)
    fh = open(ckpt_path(sort), "a", encoding="utf-8")
    failed = []

    def fetch(page, sort=sort, fh=fh, failed=failed):
        for attempt in range(5):
            try:
                rows = [flatten(d) for d in post(page, sort)["docs"]]
                with lock:
                    fh.write(json.dumps({"page": page, "rows": rows}, ensure_ascii=False) + "\n")
                    fh.flush()
                return
            except Exception:
                time.sleep(2 * (attempt + 1))
                if attempt >= 1:
                    with lock:
                        try:
                            refresh_session()
                        except Exception:
                            pass
        with lock:
            failed.append(page)

    todo = [p for p in range(1, pages + 1) if p not in done]
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        list(ex.map(fetch, todo))
    retry = list(failed)
    failed.clear()
    for p in retry:
        fetch(p)
    fh.close()
    sorts_used.append(sort)
    failed_pages = list(failed)
    if not failed_pages and len(unique_ids(sorts_used)) >= MIN_COVERAGE * expected:
        break

by_id = {}
for sort in sorts_used:
    for _, rows in sorted(load_ckpt(sort).items()):
        for r in rows:
            by_id[r["id"]] = r
final = list(by_id.values())

# Only the latest CSV by default; stale dated copies and JSON from earlier runs are
# removed unless the caller asks to keep them, so the volume stays bounded.
if not KEEP_HISTORY:
    for old in glob.glob(os.path.join(OUT, "gem_ongoing_bids_20*.*")):
        os.remove(old)
if not WRITE_JSON:
    for old in glob.glob(os.path.join(OUT, "gem_ongoing_bids_*.json")):
        os.remove(old)

artifacts = []
if final:
    fields = list(final[0].keys())
    stems = ["gem_ongoing_bids_latest"] + ([f"gem_ongoing_bids_{RUN_ID}"] if KEEP_HISTORY else [])
    for stem in stems:
        csv_path = os.path.join(OUT, stem + ".csv")
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as out_fh:
            w = csv.DictWriter(out_fh, fieldnames=fields)
            w.writeheader()
            w.writerows(final)
        artifacts.append(csv_path)
        if WRITE_JSON:
            json_path = os.path.join(OUT, stem + ".json")
            with open(json_path, "w", encoding="utf-8") as out_fh:
                json.dump(final, out_fh, ensure_ascii=False)
            artifacts.append(json_path)

coverage = len(final) / expected if expected else 0.0
complete = bool(final) and not failed_pages and coverage >= MIN_COVERAGE
if complete and not KEEP_CHECKPOINTS:
    shutil.rmtree(RUN_DIR, ignore_errors=True)

mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(final),
    "artifacts": artifacts,
    # Scope counts listing pages, the unit this crawl iterates: every page is either
    # fetched or recorded as failed. Bid coverage is reported separately, because bids
    # moving between pages mid-crawl make a per-bid count drift.
    "scope": {"discovered": pages, "processed": pages - len(failed_pages), "failed": len(failed_pages)},
    "bids_expected": expected,
    "coverage": round(coverage, 4),
    "sorts_used": sorts_used,
    "pages": pages,
    "run_id": RUN_ID,
    "checkpoints_removed": complete and not KEEP_CHECKPOINTS,
    "download": [a.replace("/app/datasets/", "/files/") for a in artifacts],
})
