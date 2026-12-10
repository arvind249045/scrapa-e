"""DoIT&C Rajasthan tender listener with a full-state ledger.

state/ledger.csv holds every tender on the DoIT&C listing: nit, title, last_date, the
"Additional / Corrigendum" column, and for open tenders the details table and NIB, RFP
and corrigendum links (as JSON columns), plus first_seen, last_seen, status (open,
closed, unknown or removed) and last_change. It is the complete current state,
downloadable in one GET from /files/govt-tenders/doitc-rajasthan/state/ledger.csv.
PDFs are linked, never downloaded.

The listing is one page, so every run reads it in full with a single request and
refreshes every row. Tenders are keyed by NIT plus title, because some rows share an NIT
and a few have none. First run (no v3 ledger): every listed tender is recorded and every
open one is opened for its details and documents. The archive is recorded from the
listing only, because opening all ~1,250 would upload ~700 MB of view state. Later runs
open only new tenders and open ones whose deadline or corrigendum count changed, and
emit them marked new or updated.

Pass `since` (an ISO timestamp, such as the `as_of` of your previous call) to get every
tender first seen or changed after it instead. A file lock serialises runs.
"""
import csv
import fcntl
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

P = mcp_params({})
INLINE_LIMIT = int(P.get("inline_limit", 200))
RETENTION_DAYS = int(P.get("retention_days", 365))
SINCE = P.get("since")
OUT = P.get("out_dir", "/app/datasets/govt-tenders/doitc-rajasthan")
STATE = os.path.join(OUT, "state")
os.makedirs(STATE, exist_ok=True)
LEDGER = os.path.join(STATE, "ledger.csv")
META = os.path.join(STATE, "meta.json")
LOCK = os.path.join(STATE, ".lock")
LEGACY = [os.path.join(STATE, "ledger.json")]
NEW_JSON = os.path.join(OUT, "new_tenders_latest.json")
NEW_CSV = os.path.join(OUT, "new_tenders_latest.csv")
VERSION = 3
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")

LIST_URL = "https://doitc.rajasthan.gov.in/Content/Tenders.aspx"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
PB = re.compile(r"__doPostBack\('([^']*)','([^']*)'\)")
FIELDS = ["key", "nit", "title", "last_date", "extra", "is_open", "details", "documents"]
LEDGER_FIELDS = FIELDS + ["sig", "first_seen", "last_seen", "status", "last_change", "last_changed_at"]


def ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def tender_key(nit, title):
    return f"{nit.strip()}||{re.sub(r'\s+', ' ', title).strip()}"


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
s.headers["User-Agent"] = UA

page = None
for attempt in range(4):
    try:
        page = s.get(LIST_URL, timeout=120)
        page.raise_for_status()
        break
    except Exception:
        if attempt == 3:
            raise
        time.sleep(5 * (attempt + 1))
soup = BeautifulSoup(page.text, "html.parser")
hidden = {i["name"]: i.get("value", "") for i in soup.find("form").find_all("input", type="hidden")
          if i.get("name")}
today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

listed = []
for tr in soup.find("table", id="cpMain_grdtenders").find_all("tr")[1:]:
    tds = tr.find_all("td")
    if len(tds) < 4:
        continue
    last_raw = tds[3].get_text(" ", strip=True)
    try:
        last = datetime.strptime(last_raw[:10], "%d/%m/%Y")
    except ValueError:
        last = None
    target = None
    for a in tr.find_all("a", href=True):
        m = PB.search(a["href"])
        if m:
            target = m.group(1)
            break
    nit = tds[1].get_text(" ", strip=True)
    title = tds[2].get_text(" ", strip=True)
    extra = tds[4].get_text(" ", strip=True) if len(tds) > 4 else ""
    listed.append({
        "key": tender_key(nit, title), "nit": nit, "title": title, "last_date": last_raw,
        "extra": extra, "is_open": bool(last and last >= today),
        "status": "open" if last and last >= today else ("unknown" if last is None else "closed"),
        "sig": f"{last_raw}|{extra}", "_target": target,
    })
if not listed:
    raise RuntimeError("the DoIT&C tender grid came back empty")

# ---- Load state -------------------------------------------------------------------------
meta = {}
if os.path.exists(META):
    with open(META, encoding="utf-8") as fh:
        meta = json.load(fh)
ledger = {}
if meta.get("version") == VERSION and os.path.exists(LEDGER):
    with open(LEDGER, encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            ledger[row["key"]] = row
first_run = not ledger


def doc_kind(label, url):
    text = (label + " " + url).lower()
    for kind, pat in (("corrigendum", r"corrigend"), ("addendum", r"addend"), ("rfp", r"\brfp|request\s*for\s*proposal"),
                      ("nib", r"\bnib\b|nit\b|notice\s*inviting"), ("boq", r"\bboq\b|bill\s*of\s*quantit")):
        if re.search(pat, text):
            return kind
    return "other"


def open_tender(t):
    data = dict(hidden)
    data["__EVENTTARGET"], data["__EVENTARGUMENT"] = t["_target"], ""
    r = s.post(LIST_URL, data=data, timeout=180)
    r.raise_for_status()
    dsoup = BeautifulSoup(r.text, "html.parser")
    details = {}
    for tr in dsoup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) == 2 and cells[0] and cells[1] and len(cells[0]) < 80:
            details[cells[0].rstrip(": ")] = cells[1][:500]
    docs, seen_urls = [], set()
    for a in dsoup.find_all("a", href=True):
        if re.search(r"\.pdf($|\?)", a["href"], re.I):
            url = urljoin(r.url, a["href"])
            if url not in seen_urls:
                seen_urls.add(url)
                label = a.get_text(" ", strip=True)[:160]
                docs.append({"url": url, "label": label, "kind": doc_kind(label, url)})
    return details, docs


def listing_fields(t):
    return {k: t[k] for k in ("key", "nit", "title", "last_date", "extra", "is_open", "status")}


# ---- Decide what to open, refresh everything else from the listing ------------------------
to_open = []
for t in listed:
    prev = ledger.get(t["key"])
    relevant = t["status"] in ("open", "unknown")
    if prev is None:
        if relevant and t["_target"]:
            to_open.append((t, "new"))
        else:
            # An archived tender: record it from the listing, nothing to announce.
            ledger[t["key"]] = {**listing_fields(t), "sig": t["sig"], "details": "", "documents": "",
                                "first_seen": FETCHED_AT, "last_seen": FETCHED_AT,
                                "last_change": "", "last_changed_at": ""}
    else:
        if prev.get("sig") != t["sig"] and relevant and t["_target"]:
            to_open.append((t, "updated"))
        else:
            prev.update(listing_fields(t))
            prev["sig"] = t["sig"]
            prev["last_seen"] = FETCHED_AT

emitted, failed = [], []
for t, change in to_open:
    for attempt in range(3):
        try:
            details, docs = open_tender(t)
            prev = ledger.get(t["key"], {})
            ledger[t["key"]] = {**listing_fields(t), "sig": t["sig"],
                                "details": json.dumps(details, ensure_ascii=False),
                                "documents": json.dumps(docs, ensure_ascii=False),
                                "first_seen": prev.get("first_seen") or FETCHED_AT, "last_seen": FETCHED_AT,
                                "last_change": change, "last_changed_at": FETCHED_AT}
            emitted.append(t["key"])
            break
        except Exception as e:
            if attempt == 2:
                failed.append({"nit": t["nit"], "error": repr(e)[:200]})
                # Keep the old row (and its old signature) so the next run retries it.
                if t["key"] in ledger:
                    ledger[t["key"]]["last_seen"] = FETCHED_AT
            time.sleep(4 * (attempt + 1))

# ---- Tenders no longer listed, and retention -------------------------------------------------
listed_keys = {t["key"] for t in listed}
cutoff = NOW - timedelta(days=RETENTION_DAYS)
for key in list(ledger):
    row = ledger[key]
    if key not in listed_keys:
        row["status"] = "removed"
        seen_at = ts(row.get("last_seen"))
        if seen_at and seen_at < cutoff:
            del ledger[key]

# ---- Persist ------------------------------------------------------------------------------
tmp = LEDGER + ".tmp"
with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(ledger.values())
os.replace(tmp, LEDGER)
meta.update(version=VERSION, updated_at=FETCHED_AT, rows=len(ledger),
            open_rows=sum(1 for r in ledger.values() if r.get("status") == "open"))
with open(META + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(meta, fh)
os.replace(META + ".tmp", META)
for legacy in LEGACY:
    if os.path.exists(legacy):
        os.remove(legacy)

# ---- Emit: this run's new and updated tenders, or everything since `since` ----------------
if SINCE:
    since_t = ts(SINCE)
    out = [r for r in ledger.values()
           if since_t is None
           or (ts(r.get("first_seen")) or NOW) > since_t
           or (ts(r.get("last_changed_at")) and ts(r.get("last_changed_at")) > since_t)]
else:
    out = [ledger[k] for k in emitted if k in ledger]


def as_json(row):
    rec = dict(row)
    for col in ("details", "documents"):
        try:
            rec[col] = json.loads(rec[col]) if rec.get(col) else ([] if col == "documents" else {})
        except (TypeError, ValueError):
            pass
    return rec


out_json = [as_json(r) for r in out]
with open(NEW_JSON, "w", encoding="utf-8") as fh:
    json.dump(out_json, fh, ensure_ascii=False, indent=1)
with open(NEW_CSV, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(out)

complete = not failed
mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(out),
    "artifacts": [NEW_JSON, NEW_CSV, LEDGER, META],
    "scope": {"discovered": len(to_open), "processed": len(to_open) - len(failed), "failed": len(failed)},
    "mode": "first_run" if first_run else "incremental",
    "as_of": FETCHED_AT,
    "since": SINCE,
    "new_count": sum(1 for k in emitted if ledger.get(k, {}).get("last_change") == "new"),
    "updated_count": sum(1 for k in emitted if ledger.get(k, {}).get("last_change") == "updated"),
    "returned_count": len(out),
    "listed_total": len(listed),
    "failed": failed[:10],
    "ledger_rows": len(ledger),
    "ledger_open_rows": sum(1 for r in ledger.values() if r.get("status") == "open"),
    "ledger_url": LEDGER.replace("/app/datasets/", "/files/"),
    "new_rows": out_json[:INLINE_LIMIT],
    "download": [NEW_JSON.replace("/app/datasets/", "/files/"), NEW_CSV.replace("/app/datasets/", "/files/")],
})
