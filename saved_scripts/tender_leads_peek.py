"""Tender peek: how many tenders are new since the production run, without writing any ledger.

Runs the live tender_leads_router and its listeners against a throwaway copy of the
production ledgers, reports what is new, then deletes the copy. Production ledgers, the
site map, cursors and Drive files are only ever read. Nothing a later run depends on is
written, so peeking any number of times changes nothing: the production run at the end of
the day stays the only thing that moves the ledgers.

Params
  sites   "all" (default): every built-in router site plus GeM, about 60.
          A list of names or URLs, e.g. ["https://mahatenders.gov.in", "GeM"], hits only those.
          A list of {"name", "url", "state", "level"} objects is passed to the router as is.
  site_workers   sites in parallel, default 6 (max 6).
  inline_limit   new tenders returned inline, default 200. The full list goes to the CSV.

For speed a peek looks only for additions: GeM never starts its weekly full crawl, and NIC
portals re-read only organisations whose tender count changed (no rotating sweep). A site
with no production ledger yet would count every tender as new; it is listed in
`sites_without_production_ledger` and its rows are left out of the totals.

Output: total_new, new_by_site, new_rows (router lead schema) and a CSV of every new tender
at /app/datasets/govt-tenders-peek/latest_peek.csv, overwritten each peek.
"""
import csv
import fcntl
import os
import re
import shutil
import uuid
from datetime import datetime, timezone

LIVE = "/app/datasets/govt-tenders"
ROUTER = "/app/datasets/scripts/tender_leads_router.py"
REPORT_DIR = "/app/datasets/govt-tenders-peek"
REPORT_CSV = os.path.join(REPORT_DIR, "latest_peek.csv")
STATE_FILES = ("ledger.csv", "meta.json")
GEM_SITE = {"name": "GeM (Government e-Marketplace)", "url": "https://bidplus.gem.gov.in/all-bids",
            "state": "All India", "level": "Central"}

P = dict(mcp_params({}) or {})
SITES = P.pop("sites", "all")
P.pop("mode", None)  # a peek is always a listen
P.pop("since", None)
P["site_workers"] = min(int(P.get("site_workers", 6)), 6)
INLINE = int(P.pop("inline_limit", 200))
P["inline_limit"] = 1000000

if SITES == "all" or SITES in (None, [], ""):
    P.pop("sites", None)
    P.pop("only", None)
    ADD_GEM = True
elif isinstance(SITES, list) and all(isinstance(s, str) for s in SITES):
    wanted = {s.strip() for s in SITES if s.strip()}
    ADD_GEM = any(re.search(r"\bgem\b", s, re.I) for s in wanted)
    P["only"] = sorted(wanted)
elif isinstance(SITES, list):
    P["sites"] = SITES
    ADD_GEM = False
else:
    raise ValueError('sites must be "all", a list of site names or URLs, or a list of site objects')

PEEK = f"/tmp/tender_peek_{uuid.uuid4().hex[:10]}"


def copy_state(src_state, dst_state):
    """Copy one production state folder under a shared lock (never mid-write). Read-only."""
    os.makedirs(dst_state, exist_ok=True)
    lock_path = os.path.join(src_state, ".lock")
    fh = open(lock_path, "r") if os.path.exists(lock_path) else None
    try:
        if fh:
            fcntl.flock(fh, fcntl.LOCK_SH)
        for name in STATE_FILES:
            src = os.path.join(src_state, name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(dst_state, name))
    finally:
        if fh:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()


with open(ROUTER, encoding="utf-8") as fh:
    code = fh.read()


def patch(old, new, count=1):
    global code
    if code.count(old) != count:
        raise RuntimeError(f"tender_leads_router changed; the peek could not find: {old[:70]!r}")
    code = code.replace(old, new)


# 1. Every state path points into the throwaway folder.
patch('os.path.join(ROOT, "govt-tenders", "router")', 'os.path.join(PEEK_ROOT, "router")')
code, n = re.subn(r'f"\{ROOT\}/govt-tenders', 'f"{PEEK_ROOT}', code)
if n < 5:
    raise RuntimeError(f"tender_leads_router changed; only {n} state paths found to redirect")
# 2. Never publish to Drive from a peek.
patch('DRIVE = bool(os.environ.get("SCRAPA_DRIVE_REMOTE"))', "DRIVE = False")
# 3. "all" includes GeM, which is not in the router's built-in list.
if ADD_GEM:
    patch('sites = P.get("sites") or [', 'DEFAULT_SITES = list(DEFAULT_SITES) + [PEEK_GEM]\nsites = P.get("sites") or [')
    if "only" in P:
        P["only"] = [x for x in P["only"] if not re.search(r"\bgem\b", x, re.I)] + [GEM_SITE["url"]]
# 4. Listeners write only inside the throwaway folder, and look only for additions.
patch('res = run_engine(route["engine"], params)',
      'params["out_dir"] = os.path.dirname(os.path.dirname(ledger_path(route)))\n'
      '            if not params["out_dir"].startswith(PEEK_ROOT + "/"):\n'
      '                raise RuntimeError("peek guard: listener would write outside the peek folder: " + params["out_dir"])\n'
      '            if route["engine"] == "gem_new_bids_listener":\n'
      '                params["full_sweep_hours"] = 10 ** 7\n'
      '            if route["engine"] == "nic_gep_tenders_listener":\n'
      '                params["sweep_orgs"] = 0\n'
      '            PEEK_ROUTES[site["url"]] = ledger_path(route)\n'
      '            res = run_engine(route["engine"], params)')
if re.search(r"/app/datasets/govt-tenders|ROOT\}/govt-tenders|ROOT, \"govt-tenders", code):
    raise RuntimeError("peek rewrite left a production state path; refusing to run")

started = datetime.now(timezone.utc)
holder, routes = {}, {}
try:
    free_mb = shutil.disk_usage("/tmp").free / 1e6
    live_mb = sum(os.path.getsize(os.path.join(d, f)) for d, _, fs in os.walk(LIVE)
                  for f in fs if os.path.basename(d) == "state" and f in STATE_FILES) / 1e6
    if free_mb < live_mb * 2 + 50:
        raise RuntimeError(f"/tmp has {free_mb:.0f} MB free, need about {live_mb * 2 + 50:.0f} MB for the ledger copy")
    copied = 0
    for dirpath, _, _ in os.walk(LIVE):
        if os.path.basename(dirpath) == "state" and os.path.exists(os.path.join(dirpath, "ledger.csv")):
            copy_state(dirpath, PEEK + dirpath[len(LIVE):])
            copied += 1
    live_map = os.path.join(LIVE, "router", "site_map.json")
    os.makedirs(os.path.join(PEEK, "router"), exist_ok=True)
    if os.path.exists(live_map):
        with open(live_map, encoding="utf-8") as fh:
            text = fh.read()
        with open(os.path.join(PEEK, "router", "site_map.json"), "w", encoding="utf-8") as fh:
            fh.write(text.replace(LIVE + "/", PEEK + "/"))

    namespace = dict(globals())
    namespace.update({
        "__name__": "peek_router",
        "PEEK_ROOT": PEEK,
        "PEEK_GEM": (GEM_SITE["name"], GEM_SITE["url"], GEM_SITE["state"], GEM_SITE["level"]),
        "PEEK_ROUTES": routes,
        "mcp_params": lambda default=None, _p=P: dict(_p) if _p else (default or {}),
        "mcp_save": lambda data, _h=holder: _h.update(result=data),
    })
    exec(compile(code, ROUTER + " (peek)", "exec"), namespace)
    res = holder.get("result")
    if not res:
        raise RuntimeError("the router finished without a result")

    # A site with no production ledger would report its whole list as new; keep it out.
    no_ledger = []
    for entry in res.get("per_site", []):
        path = routes.get(entry.get("url"))
        if not path or entry.get("status") not in ("success", "empty_page"):
            continue  # failed before or while listening; reported under sites_failed
        if not os.path.exists(LIVE + path[len(PEEK):]):
            no_ledger.append(entry["site"])
            entry["counted"] = False
    rows = [r for r in res.get("new_rows") or [] if r.get("site") not in no_ledger]

    os.makedirs(REPORT_DIR, exist_ok=True)
    fields = list(rows[0].keys()) if rows else ["lead_key", "site", "title"]
    with open(REPORT_CSV + ".tmp", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(REPORT_CSV + ".tmp", REPORT_CSV)

    by_site = {}
    for r in rows:
        by_site[r["site"]] = by_site.get(r["site"], 0) + 1
    failed = res.get("sites_failed") or []
    per_site = res.get("per_site") or []
    mcp_save({
        "status": "success",
        "workflow_complete": True,
        "source_fetched_at": res.get("source_fetched_at") or started.isoformat(timespec="seconds"),
        "records_written": len(rows),
        "artifacts": [REPORT_CSV],
        "scope": {"discovered": len(per_site), "processed": len(per_site) - len(failed), "failed": len(failed)},
        "peeked_at": started.isoformat(timespec="seconds"),
        "seconds": round((datetime.now(timezone.utc) - started).total_seconds()),
        "egress": res.get("egress"),
        "ledgers_written": False,
        "total_new": len(rows),
        "new_by_site": dict(sorted(by_site.items(), key=lambda kv: -kv[1])),
        "sites_checked": len(per_site),
        "sites_failed": failed,
        "sites_empty": res.get("sites_empty") or [],
        "sites_without_production_ledger": no_ledger,
        "per_site": [{k: e.get(k) for k in ("site", "engine", "status", "new_count", "error", "counted") if e.get(k) is not None}
                     for e in per_site],
        "new_rows": rows[:INLINE],
        "download": [REPORT_CSV.replace("/app/datasets/", "/files/")],
    })
finally:
    shutil.rmtree(PEEK, ignore_errors=True)
