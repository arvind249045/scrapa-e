"""TenderHunter: return only tenders never delivered before, for one site per call (GeM or CPPP).

State lives in SQLite at /app/datasets/tenderhunter/state.db. A tender goes new -> pending (written to
this run's batch file) -> delivered (the caller passes that batch_id back as ack_batch_id on its next
call, after writing the rows to its sheet). Pending rows are handed out again until acked, so a failed
sheet write never loses a lead; the sheet upserts on uid, so a repeat never duplicates one.

Params:
  site          "gem" | "cppp"                        (required)
  ack_batch_id  batch_id from the previous successful call for this site ("" on the first call)
  max_items     cap on rows per batch (default 5000); the rest follow on the next call
  lookback_hours  first-ever GeM scan reaches back this far (default 48)
  overlap_hours   GeM re-scans this far behind the last complete scan, for bids listed late (default 3)

GeM: pages of the all-bids-data JSON endpoint, newest bid start first, until a page predates the
cutoff. GeM refuses non-Indian IPs; this container egresses from India. CPPP: the captcha-free
Tenders-by-Organisation pages, swept in full each call (~2.5k tenders, seconds).
"""
import glob
import json
import os
import re
import sqlite3
import time
import uuid
import warnings
import html as H
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import requests

warnings.filterwarnings("ignore")  # gov.in hosts serve incomplete certificate chains

P = mcp_params({})
SITE = str(P.get("site", "")).strip().lower()
ACK = str(P.get("ack_batch_id") or "").strip()
MAX_ITEMS = int(P.get("max_items", 5000))
LOOKBACK_HOURS = int(P.get("lookback_hours", 48))
OVERLAP_HOURS = int(P.get("overlap_hours", 3))
PRUNE_DAYS = 30
ROOT = "/app/datasets/tenderhunter"
DB_PATH = os.path.join(ROOT, "state.db")
os.makedirs(os.path.join(ROOT, "batches"), exist_ok=True)

IST = timezone(timedelta(hours=5, minutes=30))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0 Safari/537.36"
FIELDS = ["uid", "source", "tender_id", "title", "buyer", "department", "published_at", "closing_at",
          "opening_at", "value_inr", "quantity", "type", "url", "tags", "scope", "matched_terms", "scraped_at"]


def ts(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def session():
    s = requests.Session()
    s.headers["User-Agent"] = UA
    s.verify = False
    return s


def retry(fn, attempts=4, on_fail=None):
    for i in range(attempts):
        try:
            return fn()
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(2 * (i + 1))
            if on_fail:
                try: on_fail()
                except Exception: pass


# ── tagging: which tenders are software / automation / AI leads ─────────────────────────────────
# (pattern, case_sensitive); acronyms are case-sensitive so "500 ML" style units and prose don't match.
TAGS = {
    "AI": [(r"\bAI\b", 1), (r"artificial intelligence", 0), (r"machine learning", 0), (r"deep learning", 0),
           (r"computer vision", 0), (r"video analytics", 0), (r"\bANPR\b", 1), (r"number plate recognition", 0),
           (r"fac(e|ial) recognition", 0), (r"chat ?bot", 0), (r"\bNLP\b", 1), (r"natural language", 0),
           (r"generative", 0), (r"\bLLM\b", 1), (r"\bOCR\b", 1), (r"predictive (maintenance|analytics)", 0),
           (r"data analytics", 0), (r"big data", 0), (r"threat intelligence", 0), (r"intelligent (transport|traffic)", 0)],
    "Automation": [(r"automation", 0), (r"\bSCADA\b", 1), (r"\bPLC\b", 1), (r"\bDCS\b", 1), (r"\bRPA\b", 1),
                   (r"robot", 0), (r"\bIoT\b", 1), (r"internet of things", 0), (r"building management system", 0),
                   (r"\bBMS\b", 1), (r"smart meter", 0), (r"automatic fare collection", 0), (r"remote monitoring", 0),
                   (r"telemetry", 0), (r"\bHMI\b", 1), (r"industrial control", 0)],
    "Software": [(r"software", 0), (r"\bERP\b", 1), (r"\bSaaS\b", 1), (r"\bSAP\b", 1),
                 (r"licen[cs]e.{0,30}(software|subscription|user)", 0), (r"web ?portal", 0), (r"online portal", 0),
                 (r"portal development", 0), (r"website", 0), (r"web application", 0), (r"mobile app", 0),
                 (r"application development", 0), (r"application software", 0), (r"cloud (service|hosting|computing|storage)", 0),
                 (r"\bdatabase\b", 0), (r"cyber ?security", 0), (r"firewall", 0), (r"antivirus", 0), (r"operating system", 0),
                 (r"\bCRM\b", 1), (r"\bHRMS\b", 1), (r"e-office", 0), (r"dashboard", 0), (r"\bREST API\b|API integration|API gateway", 0),
                 (r"data cent(er|re)", 0), (r"IT (services|system|solution)", 0), (r"system integrat", 0), (r"digital platform", 0),
                 (r"digiti[sz]ation", 0), (r"\bSIEM\b", 1)],
}
RX = {t: [re.compile(p) if cs else re.compile(p, re.I) for p, cs in ps] for t, ps in TAGS.items()}
EXCLUDE = re.compile(r"insemination|surgical robot|dashboard camera|dash cam|package unit|\bAHU|air ?condition|"
                     r"power supply cabl|three phase power|single phase", re.I)
BIG = re.compile(r"traction|civil work|construction|electrical and mechanical|electro-mechanical|E&M|substation|"
                 r"track work|building works|design verification|detail engineering", re.I)


def classify(text):
    if not text or EXCLUDE.search(text):
        return [], []
    tags, terms = [], []
    for t, rxs in RX.items():
        hit = [m.group(0) for r in rxs for m in [r.search(text)] if m]
        if hit:
            tags.append(t); terms += hit
    return tags, terms


def row(**kw):
    r = {k: kw.get(k, "") for k in FIELDS}
    r["uid"] = f"{r['source']}:{r['tender_id']}"
    tags, terms = classify(r["title"])
    r["tags"], r["matched_terms"] = "+".join(tags), ", ".join(sorted({t.lower() for t in terms}))
    r["scope"] = ("part of larger works" if BIG.search(r["title"]) else "core") if tags else ""
    r["scraped_at"] = ts(datetime.now(IST))
    return {k: "" if r[k] is None else r[k] for k in FIELDS}


# ── GeM ─────────────────────────────────────────────────────────────────────────────────────────
GEM = "https://bidplus.gem.gov.in"


def _first(d, k):
    v = d.get(k)
    return v[0] if isinstance(v, list) and v else v


def _gem_ts(v):
    # Solr sort fields look like 2026-08-20T14:03:25Z and hold IST wall-clock time despite the Z.
    return (v or "").rstrip("Z")[:19]


class Gem:
    def __init__(self):
        self.s = session()
        self.token = None
        self.refresh()

    def refresh(self):
        html = self.s.get(GEM + "/all-bids", timeout=60).text
        m = re.search(r"csrf_bd_gem_nk['\"]?\s*[:=,]\s*['\"]([0-9a-f]{16,})", html)
        self.token = m.group(1) if m else self.s.cookies.get("csrf_gem_cookie")

    def page(self, n):
        payload = {"page": n, "param": {"searchBid": "", "searchType": "fullText"},
                   "filter": {"bidStatusType": "ongoing_bids", "byType": "all", "highBidValue": "",
                              "byEndDate": {"from": "", "to": ""}, "sort": "Bid-Start-Date-Latest"}}

        def go():
            r = self.s.post(GEM + "/all-bids-data", timeout=60,
                            data={"payload": json.dumps(payload), "csrf_bd_gem_nk": self.token},
                            headers={"X-Requested-With": "XMLHttpRequest", "Referer": GEM + "/all-bids"})
            r.raise_for_status()
            return r.json()["response"]["response"]
        return retry(go, on_fail=self.refresh)


def gem_row(d):
    num = _first(d, "b_bid_number") or ""
    bid = _first(d, "b_id")
    ra = "/R/" in num
    return row(source="GeM", tender_id=num,
               title=_first(d, "bd_category_name") or _first(d, "b_category_name") or "",
               buyer=_first(d, "ba_official_details_minName") or "",
               department=_first(d, "ba_official_details_deptName") or "",
               published_at=_gem_ts(_first(d, "final_start_date_sort")),
               closing_at=_gem_ts(_first(d, "final_end_date_sort")),
               quantity=_first(d, "b_total_quantity"),
               type="Reverse Auction" if ra else "Bid",
               url=f"{GEM}/showradocumentPdf/{bid}" if ra else f"{GEM}/showbidDocument/{bid}")


def scrape_gem(cutoff, parallel=4, max_pages=1500):
    """Walks newest-first until a whole page predates the cutoff. Reverse auctions are often listed
    with a future start date, so the first pages can run ahead of now."""
    c = Gem()
    first = c.page(1)
    total_pages = (first["numFound"] + 9) // 10
    out, n, pending, reached = {}, 1, [first], False
    while True:
        for resp in pending:
            docs = resp.get("docs") or []
            for d in docs:
                r = gem_row(d)
                if r["published_at"] >= cutoff:
                    out[r["uid"]] = r
            if not docs or all(_gem_ts(_first(d, "final_start_date_sort")) < cutoff for d in docs):
                reached = True
        if reached or n >= min(total_pages, max_pages):
            break
        nxt = list(range(n + 1, min(n + parallel, total_pages, max_pages) + 1))
        with ThreadPoolExecutor(len(nxt)) as ex:
            pending = list(ex.map(c.page, nxt))
        n = nxt[-1]
    complete = reached or n >= total_pages
    return list(out.values()), {"discovered": n, "processed": n, "failed": 0,
                                "listed_total": first["numFound"], "complete": complete}


# ── CPPP ────────────────────────────────────────────────────────────────────────────────────────
CPPP = "https://eprocure.gov.in"
TITLE_RE = re.compile(r"^\[(.*)\]\s*\[(.*?)\]\s*\[([^\[\]]+)\]$", re.S)
DATE_RE = re.compile(r"\d{2}-\w{3}-\d{4}")


class Rows(HTMLParser):
    """Collects innermost <tr> rows as (cell texts, hrefs); layout tables are nested, so outer rows are dropped."""
    def __init__(self):
        super().__init__(); self.stack, self.rows = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            if self.stack: self.stack[-1]["nested"] = True
            self.stack.append({"cells": [], "hrefs": [], "nested": False, "open": False})
        elif tag in ("td", "th") and self.stack:
            self.stack[-1]["cells"].append([]); self.stack[-1]["open"] = True
        elif tag == "a" and self.stack:
            href = dict(attrs).get("href")
            if href: self.stack[-1]["hrefs"].append(href)

    def handle_endtag(self, tag):
        if tag == "tr" and self.stack:
            r = self.stack.pop()
            if not r["nested"]:
                self.rows.append(([re.sub(r"\s+", " ", " ".join(c)).strip() for c in r["cells"]], r["hrefs"]))

    def handle_data(self, data):
        if self.stack and self.stack[-1]["open"] and self.stack[-1]["cells"]:
            self.stack[-1]["cells"][-1].append(data)


def _cppp_iso(s):
    try: return datetime.strptime(s.strip(), "%d-%b-%Y %I:%M %p").strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError: return s


def scrape_cppp(cutoff):
    """Returns every active tender; the sweep is cheap, and state drops the ones already delivered."""
    s = session()

    def rows(url):
        def go():
            r = s.get(url, timeout=60); r.raise_for_status()
            p = Rows(); p.feed(r.text); return p.rows
        return retry(go)

    orgs, seen_href = [], set()
    for cells, hrefs in rows(CPPP + "/eprocure/app?page=FrontEndTendersByOrganisation&service=page"):
        if len(cells) >= 3 and hrefs and re.fullmatch(r"\d+", cells[-1]) and cells[1] != "S.No" and hrefs[0] not in seen_href:
            seen_href.add(hrefs[0]); orgs.append({"name": cells[1], "href": H.unescape(hrefs[0])})

    def fetch(org):
        try: return org, rows(CPPP + org["href"])
        except Exception: return org, None

    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(fetch, orgs))

    out = {}
    for org, org_rows in results:
        for c, _ in org_rows or []:
            if not (len(c) >= 6 and c[0].isdigit() and DATE_RE.search(c[1])):
                continue
            m = TITLE_RE.match(c[4])
            title, ref, tid = (m.group(1), m.group(2), m.group(3)) if m else (c[4], "", "")
            tid = tid.strip() or f"{ref.strip()}|{c[2]}"
            r = row(source="CPPP", tender_id=tid, title=title.strip(), buyer=org["name"],
                    department=c[5].replace("||", " / "), published_at=_cppp_iso(c[1]), closing_at=_cppp_iso(c[2]),
                    opening_at=_cppp_iso(c[3]), type=f"Ref {ref.strip()}" if ref.strip() else "",
                    url=f"{CPPP}/eprocure/app (search tender ID)")
            out[r["uid"]] = r
    failed = [o["name"] for o, r in results if r is None]
    # A failed organisation just means its tenders arrive on a later call; nothing is lost.
    return list(out.values()), {"discovered": len(orgs), "processed": len(orgs) - len(failed),
                                "failed": len(failed), "failed_orgs": failed[:10], "complete": True}


# ── state ───────────────────────────────────────────────────────────────────────────────────────
def db():
    c = sqlite3.connect(DB_PATH, timeout=60)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS tenders (
        uid TEXT PRIMARY KEY, site TEXT NOT NULL, status TEXT NOT NULL, batch_id TEXT,
        published_at TEXT, closing_at TEXT, first_seen_at TEXT NOT NULL, delivered_at TEXT, data TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS tenders_site_status ON tenders(site, status);
    CREATE TABLE IF NOT EXISTS sites (site TEXT PRIMARY KEY, scanned_from TEXT);
    CREATE TABLE IF NOT EXISTS runs (
        batch_id TEXT PRIMARY KEY, site TEXT, started_at TEXT, finished_at TEXT, cutoff TEXT,
        scanned INTEGER, new INTEGER, redelivered INTEGER, complete INTEGER, acked_at TEXT);
    """)
    return c


ADAPTERS = {"gem": scrape_gem, "cppp": scrape_cppp}
if SITE not in ADAPTERS:
    raise SystemExit(f"param 'site' must be one of {sorted(ADAPTERS)}, got {SITE!r}")

started = datetime.now(IST)
now = ts(started)
con = db()
acked = 0
if ACK:
    with con:
        acked = con.execute("UPDATE tenders SET status='delivered', delivered_at=? "
                            "WHERE batch_id=? AND site=? AND status='pending'", (now, ACK, SITE)).rowcount
        con.execute("UPDATE runs SET acked_at=? WHERE batch_id=?", (now, ACK))

prev = con.execute("SELECT scanned_from FROM sites WHERE site=?", (SITE,)).fetchone()
cutoff = ts(datetime.fromisoformat(prev[0]) - timedelta(hours=OVERLAP_HOURS)) if prev \
    else ts(started - timedelta(hours=LOOKBACK_HOURS))

rows, stats = ADAPTERS[SITE](cutoff)
complete = stats.pop("complete")

batch = f"{SITE}_{started.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
with con:
    known = {r[0] for r in con.execute("SELECT uid FROM tenders WHERE site=?", (SITE,))}
    fresh = [r for r in rows if r["uid"] not in known]
    # Leftovers from a batch that was never acked go out again, ahead of new ones.
    redo = [json.loads(r[0]) for r in con.execute(
        "SELECT data FROM tenders WHERE site=? AND status='pending' ORDER BY first_seen_at", (SITE,))]
    out = (redo + fresh)[:MAX_ITEMS]
    truncated = len(redo) + len(fresh) > MAX_ITEMS
    con.executemany(
        "INSERT INTO tenders(uid, site, status, batch_id, published_at, closing_at, first_seen_at, data) "
        "VALUES(?,?,'pending',?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET batch_id=excluded.batch_id",
        [(r["uid"], SITE, batch, r["published_at"], r["closing_at"], now, json.dumps(r, ensure_ascii=False))
         for r in out])
    # Only move the scan boundary forward when everything newer than it is now stored.
    if complete and not truncated:
        con.execute("INSERT INTO sites(site, scanned_from) VALUES(?,?) "
                    "ON CONFLICT(site) DO UPDATE SET scanned_from=excluded.scanned_from", (SITE, now))
    con.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (batch, SITE, now, ts(datetime.now(IST)), cutoff, len(rows), len(fresh), len(redo),
                 int(complete and not truncated)))
    # Delivered tenders that closed a month ago can no longer reappear in a listing.
    pruned = con.execute("DELETE FROM tenders WHERE status='delivered' AND closing_at != '' AND closing_at < ?",
                         (ts(started - timedelta(days=PRUNE_DAYS)),)).rowcount
    counts = dict(con.execute("SELECT status, COUNT(*) FROM tenders WHERE site=? GROUP BY status", (SITE,)).fetchall())
con.close()

site_dir = os.path.join(ROOT, "batches", SITE)
os.makedirs(site_dir, exist_ok=True)
for old in glob.glob(os.path.join(site_dir, "*.json")):
    if time.time() - os.path.getmtime(old) > 3 * 86400:
        os.remove(old)
batch_path = os.path.join(site_dir, batch + ".json")
with open(batch_path, "w", encoding="utf-8") as fh:
    json.dump({"site": SITE, "batch_id": batch, "count": len(out), "tenders": out}, fh, ensure_ascii=False)

mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": datetime.now(timezone.utc).isoformat(),
    "records_written": len(out),
    "artifacts": [batch_path],
    "scope": {k: stats[k] for k in ("discovered", "processed", "failed")},
    "site": SITE,
    "batch_id": batch,
    "count": len(out),
    "new": len(fresh),
    "redelivered": len(redo),
    "acked_previous": acked,
    "scanned": len(rows),
    "cutoff": cutoff,
    "scan_complete": complete and not truncated,
    "truncated": truncated,
    "state_counts": counts,
    "pruned": pruned,
    "seconds": round((datetime.now(IST) - started).total_seconds(), 1),
    "download": batch_path.replace("/app/datasets/", "/files/"),
    "extra": {k: v for k, v in stats.items() if k not in ("discovered", "processed", "failed")},
})
