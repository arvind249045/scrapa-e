"""Harvest every active tender on CPPP eProcure (eprocure.gov.in/eprocure/app) into one CSV.

The Active Tenders list sits behind a captcha, so this goes through "Tenders by
Organisation", which lists the same active tenders with no captcha: one page of
organisations with a tender count each, then one full list per organisation.
Each organisation's parsed rows are checkpointed, so a rerun with the same run_id
resumes. Tender Value is only shown on the captcha page and is not collected.

Built for a small volume: by default only cppp_active_tenders_latest.csv is kept, and
the run's checkpoints are deleted once it completes. keep_history, write_json and
keep_checkpoints turn the extra copies back on.
"""
import csv
import glob
import json
import os
import re
import shutil
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

warnings.filterwarnings("ignore")  # eprocure.gov.in serves an incomplete certificate chain

P = mcp_params({})
WORKERS = int(P.get("workers", 6))
MAX_ORGS = int(P.get("max_orgs", 0))  # 0 = every organisation; set only for quick tests
KEEP_HISTORY = bool(P.get("keep_history", False))
WRITE_JSON = bool(P.get("write_json", False))
KEEP_CHECKPOINTS = bool(P.get("keep_checkpoints", False))
OUT = P.get("out_dir", "/app/datasets/govt-tenders/cppp")
RUN_ID = P.get("run_id") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
RUN_DIR = os.path.join(OUT, "runs", RUN_ID)
os.makedirs(RUN_DIR, exist_ok=True)
CKPT = os.path.join(RUN_DIR, "orgs.jsonl")
FETCHED_AT = datetime.now(timezone.utc).isoformat()

BASE = "https://eprocure.gov.in"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
TITLE_RE = re.compile(r"^\[(.*)\]\s*\[(.*?)\]\s*\[([^\[\]]+)\]$", re.S)

s = requests.Session()
s.verify = False
s.headers["User-Agent"] = UA
lock = threading.Lock()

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
orgs, seen = [], set()
for tr in soup.find_all("tr"):
    tds = tr.find_all("td")
    if len(tds) < 3:
        continue
    a = tr.find("a", href=True)
    cnt = tds[-1].get_text(strip=True)
    name = tds[1].get_text(" ", strip=True)
    if a and re.fullmatch(r"\d+", cnt) and name != "S.No" and a["href"] not in seen:
        seen.add(a["href"])
        orgs.append({"name": name, "count": int(cnt), "href": a["href"]})
if MAX_ORGS:
    orgs = orgs[:MAX_ORGS]


def load_ckpt():
    recs = {}
    if os.path.exists(CKPT):
        with open(CKPT, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                    recs[rec["org"]] = rec
                except Exception:
                    pass
    return recs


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


done = load_ckpt()
fh = open(CKPT, "a", encoding="utf-8")


def fetch(org):
    for attempt in range(3):
        try:
            rr = s.get(BASE + org["href"], timeout=60)
            rows = parse_list(rr.text, org["name"])
            with lock:
                fh.write(json.dumps({"org": org["name"], "count": org["count"], "rows": rows},
                                    ensure_ascii=False) + "\n")
                fh.flush()
            return True
        except Exception:
            time.sleep(2 * (attempt + 1))
    return False


# Resume, but re-fetch any organisation whose tender count changed since it was
# checkpointed: an old checkpoint must not freeze stale rows into today's output.
todo = [o for o in orgs if o["name"] not in done or done[o["name"]].get("count") != o["count"]]
with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    list(ex.map(fetch, todo))
fh.close()

recs = load_ckpt()
failed_orgs = [o["name"] for o in orgs if o["name"] not in recs]
mismatched = [{"org": o["name"], "expected": o["count"], "got": len(recs[o["name"]]["rows"])}
              for o in orgs if o["name"] in recs and len(recs[o["name"]]["rows"]) != o["count"]]

unique = {}
for o in orgs:
    for row in recs.get(o["name"], {}).get("rows", []):
        unique[row["tender_id"] or (row["title"] + row["closing"])] = row
final = list(unique.values())

# Only the latest CSV by default; stale dated copies and JSON from earlier runs are
# removed unless the caller asks to keep them, so the volume stays bounded.
if not KEEP_HISTORY:
    for old in glob.glob(os.path.join(OUT, "cppp_active_tenders_20*.*")):
        os.remove(old)
if not WRITE_JSON:
    for old in glob.glob(os.path.join(OUT, "cppp_active_tenders_*.json")):
        os.remove(old)

artifacts = []
if final:
    fields = list(final[0].keys())
    stems = ["cppp_active_tenders_latest"] + ([f"cppp_active_tenders_{RUN_ID}"] if KEEP_HISTORY else [])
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

expected = sum(o["count"] for o in orgs)
# Counts can move by a tender or two between reading the organisation page and the
# lists, as tenders publish or close mid-run; that drift is not a failed harvest.
tolerance = max(5, int(expected * 0.005))
complete = bool(final) and not failed_orgs and abs(len(final) - expected) <= tolerance
if complete and not KEEP_CHECKPOINTS:
    shutil.rmtree(RUN_DIR, ignore_errors=True)

mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(final),
    "artifacts": artifacts,
    "scope": {"discovered": len(orgs), "processed": len(orgs) - len(failed_orgs), "failed": len(failed_orgs)},
    "tenders_expected": expected,
    "count_mismatches": mismatched[:10],
    "run_id": RUN_ID,
    "checkpoints_removed": complete and not KEEP_CHECKPOINTS,
    "download": [a.replace("/app/datasets/", "/files/") for a in artifacts],
})
