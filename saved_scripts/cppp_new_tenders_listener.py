"""CPPP eProcure tender listener with a full-state ledger.

state/ledger.csv holds every CPPP tender seen: tender_id, ref_no, title, organisation,
organisation_chain, published, closing, opening, plus first_seen, last_seen and status
(open or closed). It is the complete current state, downloadable in one GET from
/files/govt-tenders/cppp/state/ledger.csv.

The Active Tenders list is captcha-gated, so this reads "Tenders by Organisation": one
page of organisations with a tender count each, then one list per organisation.

First run (no v3 ledger): fetch every organisation. Later runs: re-fetch only
organisations whose count changed, plus a full sweep every `full_sweep_hours`
(default 6) to catch a tender closing while another opens in the same organisation.
A tender that leaves its organisation's active list is marked closed, and status also
follows the closing date (IST). An organisation that fails keeps its old count, so the
next run retries it.

Each run returns the tenders new in that run (new_tenders_latest.csv and inline
new_rows). Pass `since` (an ISO timestamp, such as the `as_of` of your previous call)
to get every tender first seen after it instead. A file lock serialises runs.
"""
import csv
import fcntl
import json
import os
import re
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

warnings.filterwarnings("ignore")  # eprocure.gov.in serves an incomplete certificate chain

P = mcp_params({})
WORKERS = int(P.get("workers", 6))
FULL_SWEEP_HOURS = float(P.get("full_sweep_hours", 6))
FORCE_FULL = bool(P.get("full_sweep", False))
RETENTION_DAYS = int(P.get("retention_days", 60))
INLINE_LIMIT = int(P.get("inline_limit", 200))
SINCE = P.get("since")
OUT = P.get("out_dir", "/app/datasets/govt-tenders/cppp")
STATE = os.path.join(OUT, "state")
os.makedirs(STATE, exist_ok=True)
LEDGER = os.path.join(STATE, "ledger.csv")
META = os.path.join(STATE, "meta.json")
LOCK = os.path.join(STATE, ".lock")
LEGACY = [os.path.join(STATE, "ledger.json")]
NEW_CSV = os.path.join(OUT, "new_tenders_latest.csv")
VERSION = 3
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
IST = timezone(timedelta(hours=5, minutes=30))

BASE = "https://eprocure.gov.in"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
TITLE_RE = re.compile(r"^\[(.*)\]\s*\[(.*?)\]\s*\[([^\[\]]+)\]$", re.S)
FIELDS = ["source", "tender_id", "ref_no", "title", "organisation", "organisation_chain",
          "published", "closing", "opening"]
LEDGER_FIELDS = FIELDS + ["first_seen", "last_seen", "status"]


def ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def cppp_time(value):
    try:
        return datetime.strptime(str(value).strip(), "%d-%b-%Y %I:%M %p").replace(tzinfo=IST)
    except ValueError:
        return None


def row_key(row):
    return row["tender_id"] or f"{row['title']}|{row['closing']}"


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

s = requests.Session()
s.verify = False
s.headers["User-Agent"] = UA

# ---- Load state -------------------------------------------------------------------------
meta = {}
if os.path.exists(META):
    with open(META, encoding="utf-8") as fh:
        meta = json.load(fh)
ledger = {}
if meta.get("version") == VERSION and os.path.exists(LEDGER):
    with open(LEDGER, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            ledger[row_key(row)] = row
first_run = not ledger

# ---- Discover organisations and their current counts -----------------------------------
r = None
for attempt in range(4):
    try:
        r = s.get(BASE + "/eprocure/app?page=FrontEndTendersByOrganisation&service=page", timeout=60)
        r.raise_for_status()
        break
    except Exception:
        if attempt == 3:
            raise
        time.sleep(5 * (attempt + 1))
soup = BeautifulSoup(r.text, "html.parser")
orgs, hrefs = [], set()
for tr in soup.find_all("tr"):
    tds = tr.find_all("td")
    if len(tds) < 3:
        continue
    a = tr.find("a", href=True)
    cnt = tds[-1].get_text(strip=True)
    name = tds[1].get_text(" ", strip=True)
    if a and re.fullmatch(r"\d+", cnt) and name != "S.No" and a["href"] not in hrefs:
        hrefs.add(a["href"])
        orgs.append({"name": name, "count": int(cnt), "href": a["href"]})
if not orgs:
    raise RuntimeError("the Tenders by Organisation page listed no organisations")

last_sweep = ts(meta.get("last_full_sweep"))
full = (first_run or FORCE_FULL or last_sweep is None
        or NOW - last_sweep >= timedelta(hours=FULL_SWEEP_HOURS))
old_counts = meta.get("org_counts", {})
todo = orgs if full else [o for o in orgs if old_counts.get(o["name"]) != o["count"]]


def parse_list(html, org_name):
    tbl = BeautifulSoup(html, "html.parser").find("table", id="table")
    rows = []
    if not tbl:
        return rows
    for tr in tbl.find_all("tr")[1:]:
        c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(c) < 6 or not c[0].rstrip(".").isdigit():
            continue
        m = TITLE_RE.match(c[4])
        title, ref, tid = (m.group(1), m.group(2), m.group(3)) if m else (c[4], "", "")
        rows.append({"source": "CPPP eProcure", "tender_id": tid.strip(), "ref_no": ref.strip(),
                     "title": title.strip(), "organisation": org_name, "organisation_chain": c[5],
                     "published": c[1], "closing": c[2], "opening": c[3]})
    return rows


results, failed_orgs = {}, []
fetch_lock = threading.Lock()


def fetch(org):
    for attempt in range(3):
        try:
            rows = parse_list(s.get(BASE + org["href"], timeout=60).text, org["name"])
            with fetch_lock:
                results[org["name"]] = rows
            return
        except Exception:
            time.sleep(2 * (attempt + 1))
    with fetch_lock:
        failed_orgs.append(org["name"])


with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    list(ex.map(fetch, todo))

# ---- Merge into the ledger ------------------------------------------------------------------
new_keys = []


def upsert(row):
    key = row_key(row)
    prev = ledger.get(key)
    if prev is None:
        ledger[key] = {**row, "first_seen": FETCHED_AT, "last_seen": FETCHED_AT, "status": "open"}
        new_keys.append(key)
    else:
        prev.update(row)
        prev["last_seen"] = FETCHED_AT
        prev["status"] = "open"


for org in todo:
    if org["name"] not in results:
        continue
    keys = set()
    for row in results[org["name"]]:
        upsert(row)
        keys.add(row_key(row))
    # A tender that left this organisation's active list has closed or been withdrawn.
    for key, row in ledger.items():
        if row["organisation"] == org["name"] and row["status"] == "open" and key not in keys:
            row["status"] = "closed"

# Organisations no longer listed have no active tenders left.
listed_names = {o["name"] for o in orgs}
for row in ledger.values():
    if row["organisation"] not in listed_names and row["status"] == "open":
        row["status"] = "closed"
if full and not failed_orgs:
    meta["last_full_sweep"] = FETCHED_AT

# ---- Status and retention ---------------------------------------------------------------
cutoff = NOW - timedelta(days=RETENTION_DAYS)
for key in list(ledger):
    row = ledger[key]
    closing = cppp_time(row.get("closing"))
    if closing and closing < NOW:
        row["status"] = "closed"
    ref = closing or ts(row.get("last_seen"))
    if row["status"] != "open" and ref and ref < cutoff:
        del ledger[key]

# A failed organisation keeps its old count, so the next run retries it.
counts = {o["name"]: o["count"] for o in orgs if o["name"] not in failed_orgs}
for o in orgs:
    if o["name"] in failed_orgs and o["name"] in old_counts:
        counts[o["name"]] = old_counts[o["name"]]

# ---- Persist ------------------------------------------------------------------------------
tmp = LEDGER + ".tmp"
with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(ledger.values())
os.replace(tmp, LEDGER)
meta.update(version=VERSION, updated_at=FETCHED_AT, org_counts=counts, rows=len(ledger),
            open_rows=sum(1 for r in ledger.values() if r["status"] == "open"))
with open(META + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(meta, fh)
os.replace(META + ".tmp", META)
for legacy in LEGACY:
    if os.path.exists(legacy):
        os.remove(legacy)

# ---- Emit: this run's new tenders, or everything first seen since `since` ----------------
if SINCE:
    since_t = ts(SINCE)
    out_rows = [r for r in ledger.values() if since_t is None or (ts(r.get("first_seen")) or NOW) > since_t]
else:
    out_rows = [ledger[k] for k in new_keys if k in ledger]
with open(NEW_CSV, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(out_rows)

complete = not failed_orgs
mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(out_rows),
    "artifacts": [NEW_CSV, LEDGER, META],
    "scope": {"discovered": len(todo), "processed": len(todo) - len(failed_orgs), "failed": len(failed_orgs)},
    "mode": "first_run_full_sweep" if first_run else ("full_sweep" if full else "incremental"),
    "as_of": FETCHED_AT,
    "since": SINCE,
    "new_count": len(new_keys),
    "returned_count": len(out_rows),
    "orgs_total": len(orgs),
    "orgs_fetched": len(todo),
    "failed_orgs": failed_orgs[:10],
    "ledger_rows": len(ledger),
    "ledger_open_rows": sum(1 for r in ledger.values() if r["status"] == "open"),
    "ledger_url": LEDGER.replace("/app/datasets/", "/files/"),
    "new_rows": out_rows[:INLINE_LIMIT],
    "download": [NEW_CSV.replace("/app/datasets/", "/files/")],
})
