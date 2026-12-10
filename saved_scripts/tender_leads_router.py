"""Tender leads router: one call listens to every tender site and returns only new leads.

Give it a list of sites (`sites`: [{"name", "url", "state", "level"}], for example the
rows of the Software Priority sheet), or let it use the built-in list of 58. For each
site it picks the right listener, which keeps that site's own full-state ledger:

- GeM (bidplus.gem.gov.in, gem.gov.in)      -> gem_new_bids_listener
- DoIT&C Rajasthan                            -> doitc_rajasthan_new_tenders_listener
- NIC GePNIC portals (CPPP, most states/UTs) -> nic_gep_tenders_listener
- any other tender page                       -> html_tender_page_listener

A site is classified once, by probing it for a NIC /nicgep/app or /eprocure/app
address whose "Tenders by Organisation" page lists organisations, and the answer is
cached in govt-tenders/router/site_map.json (pass refresh_map=true to redo it). A probe
that fails on a network error is not cached, so the site is probed again next run. The
listeners are the saved scrapa workflows themselves, loaded from the script library
and run in-process with their own parameters, so each stays callable on its own.

Every site's first run harvests it in full; after that only new tenders come back.
Results are mapped to one lead schema and de-duplicated across sites: by tender ID plus
title, by link for tender-page entries, or by title plus closing date otherwise.

mode "listen" (default): returns the new leads (new_leads_latest.csv and inline
new_rows) plus as_of; pass it back as `since` to get everything since then.
mode "snapshot": writes every tender in every ledger to all_tenders_snapshot.csv, one
de-duplicated CSV, to populate a sheet or database from scratch. Only open tenders by
default; include_closed=true adds the rest.

Site status in per_site: "success", "error", or "empty_page". The generic page listener
reports success even when it reads nothing, which looks exactly like a quiet day; a page
that yields fewer than two entries is therefore reported as empty_page (moved, rendered
by JavaScript, or a stub) and listed in sites_empty, so a site the listener cannot read
is never mistaken for a site with nothing new.

Where outputs go: when scrapa has Google Drive configured (SCRAPA_DRIVE_REMOTE), the CSV
goes to its Drive folder as govt-tenders/<name>.csv, shared with anyone who has the link,
together with a copy of each ledger that changed (govt-tenders/ledgers/), and nothing is
left on the volume; `download` holds the Drive links. Without Drive, or if an upload
fails, the CSV stays on the volume (the snapshot gzipped) and `download` holds /files
paths.
"""
import csv
import gzip
import hashlib
import json
import os
import re
import threading
import traceback
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

warnings.filterwarnings("ignore")

P = mcp_params({})
MODE = P.get("mode", "listen")
SINCE = P.get("since")
WORKERS = int(P.get("site_workers", 3))
ENGINE_WORKERS = int(P.get("engine_workers", 4))
INLINE_LIMIT = int(P.get("inline_limit", 500))
REFRESH_MAP = bool(P.get("refresh_map", False))
ONLY = set(P.get("only") or [])
INCLUDE_CLOSED = bool(P.get("include_closed", False))
ROOT = "/app/datasets"
OUT = os.path.join(ROOT, "govt-tenders", "router")
os.makedirs(OUT, exist_ok=True)
SITE_MAP = os.path.join(OUT, "site_map.json")
SCRIPTS = os.path.join(ROOT, "scripts")
NEW_CSV = os.path.join(OUT, "new_leads_latest.csv")
SNAPSHOT_CSV = os.path.join(OUT, "all_tenders_snapshot.csv.gz")
DRIVE = bool(os.environ.get("SCRAPA_DRIVE_REMOTE"))  # set when scrapa publishes outputs to Google Drive
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")

LEAD_FIELDS = ["lead_key", "site", "state", "level", "engine", "tender_id", "ref_no", "title", "organisation",
               "organisation_chain", "published", "closing", "opening", "status", "change", "link",
               "site_url", "first_seen", "last_seen", "also_on"]

DEFAULT_SITES = [
    ("CPPP - Central Public Procurement Portal (eProcure)", "https://eprocure.gov.in/eprocure/app", "All India", "Central"),
    ("Andhra Pradesh e-Procurement (APe Procurement)", "https://apeprocurement.gov.in", "Andhra Pradesh", "State"),
    ("Arunachal Pradesh e-Tendering", "https://arunachaltenders.gov.in", "Arunachal Pradesh", "State"),
    ("Assam e-Tendering", "https://assamtenders.gov.in", "Assam", "State"),
    ("Bihar e-Procurement 2.0", "https://eproc2.bihar.gov.in", "Bihar", "State"),
    ("Chhattisgarh e-Procurement", "https://eproc.cgstate.gov.in", "Chhattisgarh", "State"),
    ("Goa e-Procurement", "https://eprocure.goa.gov.in", "Goa", "State"),
    ("Gujarat (n)Procure", "https://tender.nprocure.com", "Gujarat", "State"),
    ("Haryana e-Tenders", "https://etenders.hry.nic.in", "Haryana", "State"),
    ("Himachal Pradesh Tenders", "https://hptenders.gov.in", "Himachal Pradesh", "State"),
    ("Jharkhand e-Tendering", "https://jharkhandtenders.gov.in", "Jharkhand", "State"),
    ("Karnataka Public Procurement Portal (KPPP / e-Proc)", "https://eproc.karnataka.gov.in", "Karnataka", "State"),
    ("Kerala e-Tenders", "https://etenders.kerala.gov.in", "Kerala", "State"),
    ("Madhya Pradesh e-Tenders", "https://mptenders.gov.in", "Madhya Pradesh", "State"),
    ("Maharashtra e-Tenders (MahaTenders)", "https://mahatenders.gov.in", "Maharashtra", "State"),
    ("Manipur e-Tendering", "https://manipurtenders.gov.in", "Manipur", "State"),
    ("Meghalaya e-Tendering", "https://meghalayatenders.gov.in", "Meghalaya", "State"),
    ("Mizoram e-Tendering", "https://mizoramtenders.gov.in", "Mizoram", "State"),
    ("Nagaland e-Tendering", "https://nagalandtenders.gov.in", "Nagaland", "State"),
    ("Odisha e-Tendering", "https://tendersodisha.gov.in", "Odisha", "State"),
    ("Punjab e-Procurement", "https://eproc.punjab.gov.in", "Punjab", "State"),
    ("Rajasthan e-Procurement", "https://eproc.rajasthan.gov.in", "Rajasthan", "State"),
    ("Sikkim e-Tendering", "https://sikkimtender.gov.in", "Sikkim", "State"),
    ("Tamil Nadu e-Tenders (TN Tenders)", "https://tntenders.gov.in", "Tamil Nadu", "State"),
    ("Telangana e-Procurement (TSTS)", "https://eprocurement.telangana.gov.in", "Telangana", "State"),
    ("Tripura e-Tendering", "https://tripuratenders.gov.in", "Tripura", "State"),
    ("Uttar Pradesh e-Tender", "https://etender.up.nic.in", "Uttar Pradesh", "State"),
    ("Uttarakhand e-Tendering", "https://uktenders.gov.in", "Uttarakhand", "State"),
    ("West Bengal e-Tendering (WB Tenders)", "https://wbtenders.gov.in", "West Bengal", "State"),
    ("Andaman & Nicobar e-Procurement", "https://eprocure.andamannicobar.gov.in", "Andaman & Nicobar Islands", "UT"),
    ("Chandigarh e-Tenders", "https://etenders.chd.nic.in", "Chandigarh", "UT"),
    ("Dadra & Nagar Haveli e-Tendering", "https://dnhtenders.gov.in", "DNH and Daman & Diu", "UT"),
    ("Delhi Government e-Procurement", "https://govtprocurement.delhi.gov.in", "Delhi", "UT"),
    ("Jammu & Kashmir e-Tendering", "https://jktenders.gov.in", "Jammu & Kashmir", "UT"),
    ("Ladakh e-Procurement", "https://tenders.ladakh.gov.in", "Ladakh", "UT"),
    ("Lakshadweep", "https://lakshadweep.gov.in", "Lakshadweep", "UT"),
    ("Puducherry e-Tendering", "https://pudutenders.gov.in", "Puducherry", "UT"),
    ("Ministry of Electronics and Information Technology (MeitY)", "https://www.meity.gov.in/tenders", "All India", "Central (IT dept/corp)"),
    ("National Informatics Centre Services Inc. (NICSI)", "https://nicsi.nic.in/tenders/", "All India", "Central (IT dept/corp)"),
    ("C-DAC", "https://www.cdac.in/index.aspx?id=tenders", "All India", "Central (IT dept/corp)"),
    ("STQC Directorate", "https://stqc.gov.in/tender", "All India", "Central (IT dept/corp)"),
    ("Digital India Corporation (DIC)", "https://dic.gov.in/notification/", "All India", "Central (IT dept/corp)"),
    ("Unique Identification Authority of India (UIDAI)", "https://uidai.gov.in/en/tenders", "All India", "Central (IT dept/corp)"),
    ("CERT-In", "https://www.cert-in.org.in/s2cMainServlet?pageid=PUBTENDERS", "All India", "Central (IT dept/corp)"),
    ("NIELIT", "https://www.nielit.gov.in/tender", "All India", "Central (IT dept/corp)"),
    ("Department of Information Technology & Communication", "https://www.ditc.arunachal.gov.in/tender.php", "Arunachal Pradesh", "State (IT dept/corp)"),
    ("Assam Electronics Development Corporation (AMTRON)", "http://amtron.in/node.php?lnk=cntTndr", "Assam", "State (IT dept/corp)"),
    ("Info Tech Corporation of Goa Ltd (ITG)", "https://infotech.goa.gov.in/", "Goa", "State (IT dept/corp)"),
    ("Gujarat Informatics Limited (GIL)", "https://gil.gujarat.gov.in/Tenders", "Gujarat", "State (IT dept/corp)"),
    ("Haryana State Electronics Development Corporation (HARTRON)", "https://www.hartron.org.in/tenders/", "Haryana", "State (IT dept/corp)"),
    ("Department of Digital Technologies & Governance", "https://ddtg.hp.gov.in/tenders-rfps-archive", "Himachal Pradesh", "State (IT dept/corp)"),
    ("H.P. State Electronics Development Corporation (HPSEDC)", "https://hpsedc.in/tenders/", "Himachal Pradesh", "State (IT dept/corp)"),
    ("Karnataka State Electronics Development Corporation (KEONICS)", "https://www.keonics.in/english/tenders", "Karnataka", "State (IT dept/corp)"),
    ("Odisha Computer Application Centre (OCAC)", "https://www.ocac.in/en/tender", "Odisha", "State (IT dept/corp)"),
    ("Department of Information Technology & Communication (DoIT&C)", "https://doitc.rajasthan.gov.in/Content/Tenders.aspx", "Rajasthan", "State (IT dept/corp)"),
    ("RajCOMP Info Services Ltd (RISL)", "https://risl.rajasthan.gov.in/Tenders", "Rajasthan", "State (IT dept/corp)"),
    ("WEBEL / Webel Technology Ltd", "https://webel.in/tenders/", "West Bengal", "State (IT dept/corp)"),
    ("J&K e-Governance Agency (JaKeGA)", "https://jakega.jk.gov.in/downloads/", "Jammu & Kashmir", "UT (IT dept/corp)"),
]

sites = P.get("sites") or [{"name": n, "url": u, "state": s, "level": l} for n, u, s, l in DEFAULT_SITES]
sites = [{**x, "name": x.get("name") or x.get("Portal name") or x.get("url") or x.get("URL"),
          "url": (x.get("url") or x.get("URL") or "").strip()} for x in sites]
sites = [x for x in sites if x["url"] and (not ONLY or x["name"] in ONLY or x["url"] in ONLY)]


def egress_ok():
    """The Tailscale exit node carries every scrape, so when the phone behind it drops
    off, all 58 sites fail the same way after minutes of retries. Probe it once and say
    so instead."""
    proxy = os.environ.get("SCRAPA_EGRESS_PROXY")
    if not proxy:
        return True, "direct (no egress proxy configured)"
    try:
        r = requests.get("https://1.1.1.1/cdn-cgi/trace", timeout=30, verify=False,
                         proxies={"http": proxy, "https": proxy})
        trace = dict(line.split("=", 1) for line in r.text.strip().splitlines() if "=" in line)
        return True, f"exit node ok, ip={trace.get('ip')} loc={trace.get('loc')}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:200]}"


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:60]


def sha(text, n=16):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:n]


# ---- Classify each site once, then cache it ---------------------------------------------------
site_map = {}
if os.path.exists(SITE_MAP) and not REFRESH_MAP:
    with open(SITE_MAP, encoding="utf-8") as fh:
        site_map = json.load(fh)
map_lock = threading.Lock()


def classify(site):
    url = site["url"]
    host = urlparse(url).netloc.lower()
    page_route = {"engine": "html_tender_page_listener",
                  "params": {"url": url, "site": site["name"], "slug": slugify(urlparse(url).netloc + urlparse(url).path)}}
    if host.endswith("gem.gov.in"):
        return {"engine": "gem_new_bids_listener", "params": {}}
    if host == "doitc.rajasthan.gov.in":
        return {"engine": "doitc_rajasthan_new_tenders_listener", "params": {}}
    try:
        r = requests.get(url, timeout=45, verify=False, headers={"User-Agent": UA})
    except Exception:
        return {**page_route, "tentative": True}  # unreachable right now: probe again next run
    m = re.search(r"(/(?:nicgep|eprocure)/app)\b", r.url + " " + r.text)
    if not m:
        return page_route
    p = urlparse(r.url)
    base = f"{p.scheme}://{p.netloc}{m.group(1)}"
    try:
        org = requests.get(base + "?page=FrontEndTendersByOrganisation&service=page", timeout=60,
                           verify=False, headers={"User-Agent": UA})
        org.raise_for_status()
    except Exception:
        return {**page_route, "tentative": True}
    soup = BeautifulSoup(org.text, "html.parser")
    orgs = sum(1 for tr in soup.find_all("tr")
               if len(tr.find_all("td")) >= 3 and tr.find("a", href=True)
               and re.fullmatch(r"\d+", tr.find_all("td")[-1].get_text(strip=True)))
    if not orgs:
        return page_route
    params = {"base_url": base, "portal": site["name"]}
    if p.netloc.lower() == "eprocure.gov.in":
        # CPPP keeps the ledger its dedicated listener already built.
        params.update(portal="CPPP eProcure", out_dir=f"{ROOT}/govt-tenders/cppp")
    return {"engine": "nic_gep_tenders_listener", "params": params}


# ---- Run a saved listener in-process ----------------------------------------------------------
def run_engine(engine, params):
    path = os.path.join(SCRIPTS, f"{engine}.py")
    with open(path, encoding="utf-8") as fh:
        code = fh.read()
    holder = {}
    namespace = {"__name__": f"router_{engine}",
                 "mcp_params": lambda default=None, _p=params: dict(_p) if _p else (default or {}),
                 "mcp_save": lambda data, _h=holder: _h.update(result=data)}
    exec(compile(code, path, "exec"), namespace)
    return holder.get("result") or {}


def to_leads(site, engine, rows):
    leads = []
    for r in rows:
        if engine == "gem_new_bids_listener":
            lead = {"tender_id": r.get("bid_number"), "title": r.get("items"),
                    "organisation": " / ".join(x for x in (r.get("ministry"), r.get("department")) if x),
                    "published": r.get("start_date"), "closing": r.get("end_date"), "link": r.get("url")}
        elif engine == "doitc_rajasthan_new_tenders_listener":
            docs = r.get("documents") or []
            if isinstance(docs, str):
                try:
                    docs = json.loads(docs)
                except ValueError:
                    docs = []
            rfp = next((d["url"] for d in docs if d.get("kind") == "rfp"), docs[0]["url"] if docs else "")
            lead = {"tender_id": r.get("nit"), "title": r.get("title"), "organisation": "DoIT&C / RISL Rajasthan",
                    "closing": r.get("last_date"), "change": r.get("last_change"), "link": rfp}
        elif engine == "nic_gep_tenders_listener":
            lead = {k: r.get(k) for k in ("tender_id", "ref_no", "title", "organisation", "organisation_chain",
                                          "published", "closing", "opening")}
            lead["link"] = site["url"]
        else:
            lead = {"title": r.get("title"), "link": r.get("url"), "published": r.get("dates"),
                    "organisation": site["name"]}
        lead.update(site=site["name"], state=site.get("state", ""), level=site.get("level", ""), engine=engine,
                    site_url=site["url"], status=r.get("status"), first_seen=r.get("first_seen"),
                    last_seen=r.get("last_seen"), change=lead.get("change") or "new")
        leads.append(lead)
    return leads


def dedupe_key(lead):
    # NIC tender IDs are generated per portal and can collide across states, so an ID only
    # identifies a tender together with its title.
    tid = (lead.get("tender_id") or "").strip().upper()
    title = re.sub(r"[^a-z0-9]+", " ", (lead.get("title") or "").lower()).strip()[:120]
    if tid:
        return f"id:{tid}:{sha(title, 8)}"
    if lead.get("engine") == "html_tender_page_listener" and lead.get("link"):
        return "u:" + sha(lead["link"])
    return "t:" + sha(f"{title}|{lead.get('closing') or ''}")


def ledger_path(route):
    """Where a site's listener keeps its ledger."""
    engine, params = route["engine"], route["params"]
    if engine == "gem_new_bids_listener":
        return f"{ROOT}/govt-tenders/gem/state/ledger.csv"
    if engine == "doitc_rajasthan_new_tenders_listener":
        return f"{ROOT}/govt-tenders/doitc-rajasthan/state/ledger.csv"
    if engine == "nic_gep_tenders_listener":
        slug = re.sub(r"[^a-z0-9]+", "_", urlparse(params["base_url"]).netloc.lower()).strip("_")
        return os.path.join(params.get("out_dir") or f"{ROOT}/govt-tenders/nic/{slug}", "state", "ledger.csv")
    return os.path.join(f"{ROOT}/govt-tenders/pages/{params['slug']}", "state", "ledger.csv")


def snapshot_rows(route):
    """Every row of a site's ledger, read straight from disk."""
    path = ledger_path(route)
    if not os.path.exists(path):
        raise FileNotFoundError(f"no ledger yet at {path}; run mode=listen first")
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not INCLUDE_CLOSED:
        rows = [r for r in rows if r.get("status") in ("open", "listed", "unknown", "")]
    return rows


EGRESS_OK, EGRESS = egress_ok()
if not EGRESS_OK:
    raise RuntimeError(
        "the egress proxy (Tailscale exit node) is not reachable, so nothing was fetched: "
        + EGRESS + ". Check that the exit node device is online in Tailscale.")

results, lock = [], threading.Lock()


def process(site):
    entry = {"site": site["name"], "url": site["url"]}
    try:
        with map_lock:
            cached = site_map.get(site["url"])
        route = cached or classify(site)
        if not cached and not route.get("tentative"):
            with map_lock:
                site_map[site["url"]] = route
        entry["engine"] = route["engine"]
        entry["ledger_path"] = ledger_path(route)
        if route.get("tentative"):
            entry["probe"] = "site unreachable during classification; will be probed again next run"
        if MODE == "snapshot":
            rows = snapshot_rows(route)
            entry.update(status="success", rows=len(rows))
            leads = to_leads(site, route["engine"], rows)
        else:
            # The router reads rows inline, so listeners skip their own copy of the CSV.
            params = dict(route["params"], inline_limit=100000, write_csv=False)
            if route["engine"] == "nic_gep_tenders_listener":
                params["workers"] = ENGINE_WORKERS
            if SINCE:
                params["since"] = SINCE
            res = run_engine(route["engine"], params)
            rows = res.get("new_rows") or []
            status = res.get("status", "unknown")
            if (route["engine"] == "html_tender_page_listener" and status == "success"
                    and (res.get("items_on_page") or 0) < 2):
                status = "empty_page"
            entry.update(status=status, mode=res.get("mode"), new_count=res.get("new_count"),
                         returned=len(rows), ledger_rows=res.get("ledger_rows"), ledger_url=res.get("ledger_url"),
                         items_on_page=res.get("items_on_page"), needs_custom_scraper=res.get("needs_custom_scraper"))
            leads = to_leads(site, route["engine"], rows)
    except Exception as e:
        entry.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}",
                     trace=traceback.format_exc(limit=2)[-300:])
        leads = []
    with lock:
        results.append((entry, leads))


with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    list(ex.map(process, sites))

with open(SITE_MAP + ".tmp", "w", encoding="utf-8") as fh:
    json.dump(site_map, fh, indent=1)
os.replace(SITE_MAP + ".tmp", SITE_MAP)

# ---- Merge, de-duplicate across sites, and write -----------------------------------------
merged, per_site = {}, []
for entry, leads in sorted(results, key=lambda x: x[0]["site"]):
    per_site.append(entry)
    for lead in leads:
        key = dedupe_key(lead)
        if key in merged:
            prior = merged[key]
            if lead["site"] != prior["site"]:
                prior["also_on"] = "; ".join(x for x in (prior.get("also_on"), lead["site"]) if x)
            continue
        lead["lead_key"] = key
        lead["also_on"] = ""
        merged[key] = lead
leads = list(merged.values())


def write_leads(path, gz=False):
    opener = gzip.open if gz else open
    with opener(path + ".tmp", "wt", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=LEAD_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(leads)
    os.replace(path + ".tmp", path)


# Drive first: the CSV is built in /tmp (container disk, not the volume) and uploaded.
name = "all_tenders_snapshot" if MODE == "snapshot" else "new_leads_latest"
volume_path = SNAPSHOT_CSV if MODE == "snapshot" else NEW_CSV
drive_link, drive_error = None, None
if DRIVE:
    tmp_path = f"/tmp/{name}.csv"
    write_leads(tmp_path)
    try:
        drive_link = mcp_drive_put(tmp_path, f"govt-tenders/{name}.csv", delete_local=True)
    except Exception as e:
        drive_error = f"{type(e).__name__}: {str(e)[:300]}"
    if os.path.exists(tmp_path):
        os.remove(tmp_path)
if drive_link:
    if os.path.exists(volume_path):
        os.remove(volume_path)  # stale copy from before Drive publishing
    artifacts, download = [SITE_MAP], [drive_link]
    # Copy the ledgers that changed; a re-upload keeps each file's link.
    for entry in per_site:
        path = entry.get("ledger_path")
        changed = MODE == "snapshot" or entry.get("new_count") or (entry.get("mode") or "").startswith("first")
        if path and changed and os.path.exists(path):
            rel = os.path.relpath(os.path.dirname(os.path.dirname(path)), f"{ROOT}/govt-tenders").replace("/", "_")
            try:
                entry["drive_ledger"] = mcp_drive_put(path, f"govt-tenders/ledgers/{rel}.csv")
            except Exception as e:
                entry["drive_ledger_error"] = f"{type(e).__name__}: {str(e)[:200]}"
else:
    write_leads(volume_path, gz=MODE == "snapshot")
    artifacts, download = [volume_path, SITE_MAP], [volume_path.replace("/app/datasets/", "/files/")]
for entry in per_site:
    entry.pop("ledger_path", None)

failed = [e for e in per_site if e.get("status") not in ("success", "empty_page")]
empty = [e for e in per_site if e.get("status") == "empty_page"]
mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(leads),
    "artifacts": artifacts,
    "drive_error": drive_error,
    "scope": {"discovered": len(sites), "processed": len(sites) - len(failed), "failed": len(failed)},
    "mode": MODE,
    "egress": EGRESS,
    "as_of": FETCHED_AT,
    "since": SINCE,
    "lead_count": len(leads),
    "duplicates_merged": sum(len(l) for _, l in results) - len(leads),
    "engines": {k: sum(1 for e in per_site if e.get("engine") == k) for k in {e.get("engine") for e in per_site}},
    "sites_failed": [{"site": e["site"], "status": e.get("status"), "error": e.get("error")} for e in failed][:60],
    "sites_empty": [{"site": e["site"], "url": e["url"], "items_on_page": e.get("items_on_page")} for e in empty],
    "per_site": per_site,
    "new_rows": leads[:INLINE_LIMIT],
    "download": download,
})
