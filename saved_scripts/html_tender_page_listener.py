"""Generic tender-page listener with a full-state ledger, one page per run.

For organisations that publish tenders on their own web page rather than an
e-procurement platform (IT departments, state IT corporations, PSUs). Pass `url` (the
tender page) and `site` (a display name). Each site keeps its own ledger, by default at
govt-tenders/pages/<slug>/state/ledger.csv, with the columns key, site, title, url,
context, dates, first_seen, last_seen and status (listed or removed).

The page is fetched as plain HTML first. If that yields fewer than `min_items` tender
entries and `render` is "auto", it is rendered in headless Chromium through the same
egress proxy, for pages that build their list with JavaScript. A tender entry is a link
whose text, address or table row mentions a tender, RFP, EOI, NIT, bid, corrigendum,
quotation or empanelment, or that points at a PDF; navigation menus are skipped.
Documents are linked, never downloaded.

First run (no ledger): every entry on the page is recorded and returned. Later runs
return only entries not seen before. Pass `since` (an ISO timestamp, such as the `as_of`
of your previous call) to get every entry first seen after it instead. Entries that
disappear from the page are marked removed. A file lock serialises runs.
"""
import csv
import fcntl
import hashlib
import json
import os
import re
import time
import warnings
from datetime import datetime, timedelta, timezone
from urllib.parse import urldefrag, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

warnings.filterwarnings("ignore")

P = mcp_params({})
URL = (P.get("url") or "").strip()
if not URL:
    raise ValueError("url is required: the page that lists the tenders")
SITE = P.get("site") or urlparse(URL).netloc
SLUG = P.get("slug") or re.sub(r"[^a-z0-9]+", "_", (urlparse(URL).netloc + urlparse(URL).path).lower()).strip("_")[:60]
RENDER = P.get("render", "auto")  # auto, static or browser
MIN_ITEMS = int(P.get("min_items", 2))
INLINE_LIMIT = int(P.get("inline_limit", 200))
RETENTION_DAYS = int(P.get("retention_days", 180))
SINCE = P.get("since")
WRITE_CSV = bool(P.get("write_csv", True))  # the router reads new_rows inline and passes false
OUT = P.get("out_dir", f"/app/datasets/govt-tenders/pages/{SLUG}")
STATE = os.path.join(OUT, "state")
os.makedirs(STATE, exist_ok=True)
LEDGER = os.path.join(STATE, "ledger.csv")
META = os.path.join(STATE, "meta.json")
LOCK = os.path.join(STATE, ".lock")
NEW_CSV = os.path.join(OUT, "new_tenders_latest.csv")
VERSION = 3
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
LEDGER_FIELDS = ["key", "site", "title", "url", "context", "dates", "first_seen", "last_seen", "status"]

TENDERISH = re.compile(r"tender|\brfp\b|\brfq\b|\beoi\b|expression of interest|\bnit\b|\bnib\b|notice inviting|"
                       r"\bbid\b|bidding|corrigendum|addendum|quotation|empanel|procure|\bgem/", re.I)
GENERIC_TEXT = re.compile(r"^(download|view|click here|here|details?|more|read more|pdf|open|link|\d+(\.\d+)?\s*(kb|mb))$", re.I)
NAV_TEXT = re.compile(r"^(tenders?|archives?|home|tenders? archive|current tenders?|active tenders?|e-?tenders?|"
                      r"old tenders?|tender notices?)$", re.I)
DATE_RE = re.compile(r"\b(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},\s+\d{4})\b")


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
            raise RuntimeError("another run for this page still holds the lock after 15 minutes")
        time.sleep(5)
        waited += 5


def fetch_static(url):
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=60, verify=False, headers={"User-Agent": UA})
            r.raise_for_status()
            return r.text, r.url
        except Exception as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise last


def fetch_rendered(url):
    from playwright.sync_api import sync_playwright
    proxy = os.environ.get("SCRAPA_EGRESS_PROXY")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"],
                                    proxy={"server": proxy} if proxy else None)
        try:
            page = browser.new_context(user_agent=UA, ignore_https_errors=True).new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(4000)
            return page.content(), page.url
        finally:
            browser.close()


def extract(html, base):
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup.find_all(["nav", "header", "footer", "script", "style", "noscript"]):
        junk.decompose()
    items, seen = [], set()
    page_url = urldefrag(base)[0]
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "mailto:", "tel:")) or href in ("#", ""):
            continue
        link = urldefrag(urljoin(base, href))[0]
        if link == page_url:
            continue
        text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
        row = a.find_parent(["tr", "li", "p", "div"])
        context = re.sub(r"\s+", " ", row.get_text(" ", strip=True))[:400] if row else text
        is_pdf = bool(re.search(r"\.pdf($|\?)", link, re.I))
        if not (is_pdf or TENDERISH.search(text) or TENDERISH.search(link) or TENDERISH.search(context)):
            continue
        if NAV_TEXT.match(text) and not is_pdf:
            continue
        title = text if text and not GENERIC_TEXT.match(text) and len(text) > 8 else context[:250]
        if not title or len(title) < 6:
            continue
        key = hashlib.sha1(link.encode("utf-8")).hexdigest()[:16]
        if key in seen:
            continue
        seen.add(key)
        items.append({"key": key, "site": SITE, "title": title[:300], "url": link, "context": context,
                      "dates": " | ".join(dict.fromkeys(DATE_RE.findall(context)))[:120]})
    return items


html, final_url = fetch_static(URL)
items, mode = extract(html, final_url), "static"
if RENDER == "browser" or (RENDER == "auto" and len(items) < MIN_ITEMS):
    try:
        r_html, r_url = fetch_rendered(URL)
        r_items = extract(r_html, r_url)
        if len(r_items) >= len(items):
            items, mode, final_url = r_items, "browser", r_url
    except Exception as e:
        mode = f"static (browser failed: {type(e).__name__})"

# ---- Load state and merge --------------------------------------------------------------------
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

new_keys, current = [], set()
for it in items:
    current.add(it["key"])
    prev = ledger.get(it["key"])
    if prev is None:
        ledger[it["key"]] = {**it, "first_seen": FETCHED_AT, "last_seen": FETCHED_AT, "status": "listed"}
        new_keys.append(it["key"])
    else:
        prev.update(it)
        prev["last_seen"] = FETCHED_AT
        prev["status"] = "listed"

# Only mark entries removed when the page clearly still worked, so an empty or broken
# response never wipes the whole ledger.
page_ok = len(items) >= max(1, int(0.3 * sum(1 for r in ledger.values() if r["status"] == "listed")))
cutoff = NOW - timedelta(days=RETENTION_DAYS)
for key in list(ledger):
    row = ledger[key]
    if key not in current and page_ok:
        row["status"] = "removed"
    seen_at = ts(row.get("last_seen"))
    if row["status"] == "removed" and seen_at and seen_at < cutoff:
        del ledger[key]

tmp = LEDGER + ".tmp"
with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=LEDGER_FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(ledger.values())
os.replace(tmp, LEDGER)
meta.update(version=VERSION, site=SITE, url=URL, fetch_mode=mode, updated_at=FETCHED_AT, rows=len(ledger),
            listed_rows=sum(1 for r in ledger.values() if r["status"] == "listed"))
with open(META + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(meta, fh)
os.replace(META + ".tmp", META)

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

mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(out_rows),
    "artifacts": ([NEW_CSV] if WRITE_CSV else []) + [LEDGER, META],
    "scope": {"discovered": 1, "processed": 1, "failed": 0},
    "site": SITE,
    "url": URL,
    "fetch_mode": mode,
    "items_on_page": len(items),
    "needs_custom_scraper": len(items) == 0,
    "mode": "first_run" if first_run else "incremental",
    "as_of": FETCHED_AT,
    "since": SINCE,
    "new_count": len(new_keys),
    "returned_count": len(out_rows),
    "ledger_rows": len(ledger),
    "ledger_url": LEDGER.replace("/app/datasets/", "/files/"),
    "new_rows": out_rows[:INLINE_LIMIT],
    "download": [NEW_CSV.replace("/app/datasets/", "/files/")] if WRITE_CSV else [],
})
