"""NIC GePNIC e-procurement listener with a full-state ledger, one portal per run.

CPPP and most Indian state and UT e-procurement portals run NIC's GePNIC software, so
one listener covers all of them. Pass `base_url` (the portal's .../nicgep/app or
.../eprocure/app address) and `portal` (a display name). Each portal keeps its own
ledger, by default at govt-tenders/nic/<slug>/state/ledger.csv, with the columns
source (the portal name), tender_id, ref_no, title, organisation, organisation_chain,
published, closing, opening, first_seen, last_seen and status (open or closed).

The Active Tenders list is captcha-gated, so this reads "Tenders by Organisation": one
page of organisations with a tender count each, then each organisation's list, following
its "Next" pages when a long list is paginated.

First run (no v3 ledger): fetch every organisation. Later runs never re-read the whole
portal. They fetch the organisations whose tender count changed, which is exact for
tenders added or removed, plus a rotating slice of the least recently verified
organisations (`sweep_fraction`, default 0.15, or `sweep_orgs`), which catches the one
case a count cannot see: a tender added and another removed between runs. Every
organisation comes round within a few runs and the cost of a run stays flat.
`full_sweep: true` forces one complete pass. A tender that leaves its organisation's
active list is marked closed, and status also follows the closing date (IST). An
organisation that fails keeps its old count, so the next run retries it.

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
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

warnings.filterwarnings("ignore")  # many NIC portals serve incomplete certificate chains

P = mcp_params({})
BASE_URL = (P.get("base_url") or "").rstrip("/")
if not BASE_URL:
    raise ValueError("base_url is required, e.g. https://mahatenders.gov.in/nicgep/app")
PORTAL = P.get("portal") or urlparse(BASE_URL).netloc
SLUG = P.get("slug") or re.sub(r"[^a-z0-9]+", "_", urlparse(BASE_URL).netloc.lower()).strip("_")
WORKERS = int(P.get("workers", 6))
FORCE_FULL = bool(P.get("full_sweep", False))
SWEEP_FRACTION = float(P.get("sweep_fraction", 0.15))  # share of organisations reconciled per run
SWEEP_ORGS = int(P["sweep_orgs"]) if P.get("sweep_orgs") is not None else None
RETENTION_DAYS = int(P.get("retention_days", 60))
INLINE_LIMIT = int(P.get("inline_limit", 200))
MAX_LIST_PAGES = int(P.get("max_list_pages", 300))
SINCE = P.get("since")
WRITE_CSV = bool(P.get("write_csv", True))  # the router reads new_rows inline and passes false
OUT = P.get("out_dir", f"/app/datasets/govt-tenders/nic/{SLUG}")
STATE = os.path.join(OUT, "state")
os.makedirs(STATE, exist_ok=True)
LEDGER = os.path.join(STATE, "ledger.csv")
META = os.path.join(STATE, "meta.json")
LOCK = os.path.join(STATE, ".lock")
NEW_CSV = os.path.join(OUT, "new_tenders_latest.csv")
VERSION = 3
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
IST = timezone(timedelta(hours=5, minutes=30))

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


def nic_time(value):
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
            raise RuntimeError("another run for this portal still holds the lock after 15 minutes")
        time.sleep(5)
        waited += 5

s = requests.Session()
s.verify = False
s.headers["User-Agent"] = UA


def get(url, timeout=60):
    last = None
    for attempt in range(3):
        try:
            r = s.get(url, timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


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


def next_link(soup):
    for a in soup.find_all("a", href=True):
        if re.match(r"^\s*next\b", a.get_text(" ", strip=True), re.I):
            return a["href"]
    return None


# ---- Discover organisations and their current counts -----------------------------------
orgs, hrefs = [], set()
page_url = BASE_URL + "?page=FrontEndTendersByOrganisation&service=page"
for _ in range(50):  # the organisation list itself may paginate on very large portals
    soup = BeautifulSoup(get(page_url).text, "html.parser")
    for tr in soup.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue
        a = tr.find("a", href=True)
        cnt = tds[-1].get_text(strip=True)
        name = tds[1].get_text(" ", strip=True)
        if a and re.fullmatch(r"\d+", cnt) and name != "S.No" and a["href"] not in hrefs:
            hrefs.add(a["href"])
            orgs.append({"name": name, "count": int(cnt), "href": urljoin(BASE_URL, a["href"])})
    nxt = next_link(soup)
    if not nxt:
        break
    page_url = urljoin(BASE_URL, nxt)
if not orgs:
    raise RuntimeError(f"{PORTAL}: the Tenders by Organisation page listed no organisations")

# Which organisations to fetch this run.
#
# An organisation whose tender count changed must be fetched: that is how new tenders
# are found, and the count is exact for tenders added or removed. On top of that a
# rotating slice of the least recently verified organisations is re-read, which catches
# the one case a count cannot see, an add and a remove that cancel out. Every
# organisation comes round within a few runs, and no run after the first pays for the
# whole portal, so polling cost stays flat instead of spiking on a schedule.
old_counts = meta.get("org_counts", {})
checked = dict(meta.get("org_checked") or {})
changed = [o for o in orgs if old_counts.get(o["name"]) != o["count"]]
if first_run or FORCE_FULL:
    todo = orgs
else:
    slice_size = SWEEP_ORGS if SWEEP_ORGS is not None else max(3, round(len(orgs) * SWEEP_FRACTION))
    changed_names = {o["name"] for o in changed}
    stale = sorted((o for o in orgs if o["name"] not in changed_names),
                   key=lambda o: checked.get(o["name"]) or "")
    todo = changed + stale[:slice_size]


def parse_rows(soup, org_name):
    tbl = soup.find("table", id="table")
    rows = []
    if not tbl:
        return rows
    for tr in tbl.find_all("tr")[1:]:
        c = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(c) < 6 or not c[0].rstrip(".").isdigit():
            continue
        m = TITLE_RE.match(c[4])
        title, ref, tid = (m.group(1), m.group(2), m.group(3)) if m else (c[4], "", "")
        rows.append({"source": PORTAL, "tender_id": tid.strip(), "ref_no": ref.strip(),
                     "title": title.strip(), "organisation": org_name, "organisation_chain": c[5],
                     "published": c[1], "closing": c[2], "opening": c[3]})
    return rows


results, failed_orgs, mismatches = {}, [], []
fetch_lock = threading.Lock()


def fetch(org):
    for attempt in range(3):
        try:
            rows, url, pages = [], org["href"], 0
            while url and pages < MAX_LIST_PAGES:
                soup = BeautifulSoup(get(url).text, "html.parser")
                rows.extend(parse_rows(soup, org["name"]))
                pages += 1
                nxt = next_link(soup)
                url = urljoin(BASE_URL, nxt) if nxt else None
            with fetch_lock:
                results[org["name"]] = rows
                if len(rows) != org["count"]:
                    mismatches.append({"org": org["name"], "expected": org["count"], "got": len(rows),
                                       "pages": pages})
            return
        except Exception:
            time.sleep(3 * (attempt + 1))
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

listed_names = {o["name"] for o in orgs}
for row in ledger.values():
    if row["organisation"] not in listed_names and row["status"] == "open":
        row["status"] = "closed"
for org in todo:
    if org["name"] in results:
        checked[org["name"]] = FETCHED_AT
checked = {name: when for name, when in checked.items() if name in listed_names}
# The oldest per-organisation check: every organisation has been verified since then.
verified_since = min(checked.values()) if orgs and len(checked) == len(orgs) else None

# ---- Status and retention ---------------------------------------------------------------
cutoff = NOW - timedelta(days=RETENTION_DAYS)
for key in list(ledger):
    row = ledger[key]
    closing = nic_time(row.get("closing"))
    if closing and closing < NOW:
        row["status"] = "closed"
    ref = closing or ts(row.get("last_seen"))
    if row["status"] != "open" and ref and ref < cutoff:
        del ledger[key]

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
meta.update(version=VERSION, portal=PORTAL, base_url=BASE_URL, updated_at=FETCHED_AT, org_counts=counts,
            org_checked=checked, last_full_sweep=verified_since or meta.get("last_full_sweep"),
            rows=len(ledger), open_rows=sum(1 for r in ledger.values() if r["status"] == "open"))
with open(META + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(meta, fh)
os.replace(META + ".tmp", META)

# ---- Emit: this run's new tenders, or everything first seen since `since` ----------------
if SINCE:
    since_t = ts(SINCE)
    out_rows = [r for r in ledger.values() if since_t is None or (ts(r.get("first_seen")) or NOW) > since_t]
else:
    out_rows = [ledger[k] for k in new_keys if k in ledger]
if WRITE_CSV:
    with open(NEW_CSV, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(out_rows)
elif os.path.exists(NEW_CSV):
    os.remove(NEW_CSV)  # stale copy of an earlier run; the ledger holds everything

complete = not failed_orgs
mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(out_rows),
    "artifacts": ([NEW_CSV] if WRITE_CSV else []) + [LEDGER, META],
    "scope": {"discovered": len(todo), "processed": len(todo) - len(failed_orgs), "failed": len(failed_orgs)},
    "portal": PORTAL,
    "base_url": BASE_URL,
    "mode": "first_run_full_sweep" if first_run else ("forced_full_sweep" if FORCE_FULL else "incremental"),
    "orgs_changed": len(changed),
    "orgs_rotated": len(todo) - len(changed),
    "every_org_verified_since": verified_since,
    "as_of": FETCHED_AT,
    "since": SINCE,
    "new_count": len(new_keys),
    "returned_count": len(out_rows),
    "orgs_total": len(orgs),
    "orgs_fetched": len(todo),
    "failed_orgs": failed_orgs[:10],
    "count_mismatches": mismatches[:10],
    "ledger_rows": len(ledger),
    "ledger_open_rows": sum(1 for r in ledger.values() if r["status"] == "open"),
    "ledger_url": LEDGER.replace("/app/datasets/", "/files/"),
    "new_rows": out_rows[:INLINE_LIMIT],
    "download": [NEW_CSV.replace("/app/datasets/", "/files/")] if WRITE_CSV else [],
})
