"""Harvest DoIT&C Rajasthan tenders with their details and document links.

doitc.rajasthan.gov.in/Content/Tenders.aspx lists every tender ever published in one
ASP.NET grid. Each NIT is a __doPostBack link to TenderDetails.aspx, which carries the
tender's details table and direct links to its NIB, RFP and corrigendum PDFs. This
opens each selected tender and records those details and links. PDFs are NOT
downloaded: reading them happens downstream, which keeps the volume small. Every
tender is checkpointed, so a rerun with the same run_id resumes.
"""
import csv
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

P = mcp_params({})
INCLUDE_CLOSED = bool(P.get("include_closed", False))
MAX_TENDERS = int(P.get("max_tenders", 0))  # 0 = every selected tender
OUT = P.get("out_dir", "/app/datasets/govt-tenders/doitc-rajasthan")
RUN_ID = P.get("run_id") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
RUN_DIR = os.path.join(OUT, "runs", RUN_ID)
os.makedirs(RUN_DIR, exist_ok=True)
CKPT = os.path.join(RUN_DIR, "tenders.jsonl")
FETCHED_AT = datetime.now(timezone.utc).isoformat()

LIST_URL = "https://doitc.rajasthan.gov.in/Content/Tenders.aspx"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
PB = re.compile(r"__doPostBack\('([^']*)','([^']*)'\)")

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

tenders = []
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
    tenders.append({
        "sno": tds[0].get_text(strip=True), "nit": tds[1].get_text(" ", strip=True),
        "title": tds[2].get_text(" ", strip=True), "last_date": last_raw,
        "date_unparsed": last is None, "is_open": bool(last and last >= today),
        "extra": tds[4].get_text(" ", strip=True) if len(tds) > 4 else "", "_target": target,
    })

selected = [t for t in tenders if t["_target"] and (INCLUDE_CLOSED or t["is_open"] or t["date_unparsed"])]
if MAX_TENDERS:
    selected = selected[:MAX_TENDERS]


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
    docs, seen = [], set()
    for a in dsoup.find_all("a", href=True):
        if re.search(r"\.pdf($|\?)", a["href"], re.I):
            url = urljoin(r.url, a["href"])
            if url not in seen:
                seen.add(url)
                label = a.get_text(" ", strip=True)[:160]
                docs.append({"url": url, "label": label, "kind": doc_kind(label, url)})
    rec = {k: v for k, v in t.items() if not k.startswith("_")}
    rec.update({"details": details, "documents": docs})
    return rec


done = {}
if os.path.exists(CKPT):
    with open(CKPT, encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
                done[rec["nit"]] = rec
            except Exception:
                pass

failed = []
with open(CKPT, "a", encoding="utf-8") as ck:
    for t in selected:
        if t["nit"] in done:
            continue
        for attempt in range(3):
            try:
                rec = open_tender(t)
                ck.write(json.dumps(rec, ensure_ascii=False) + "\n")
                ck.flush()
                done[t["nit"]] = rec
                break
            except Exception as e:
                if attempt == 2:
                    failed.append({"nit": t["nit"], "error": repr(e)[:200]})
                time.sleep(4 * (attempt + 1))

records = [done[t["nit"]] for t in selected if t["nit"] in done]
artifacts = []
for stem in (f"doitc_rajasthan_tenders_{RUN_ID}", "doitc_rajasthan_tenders_latest"):
    json_path = os.path.join(OUT, stem + ".json")
    csv_path = os.path.join(OUT, stem + ".csv")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False, indent=1)
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["nit", "title", "last_date", "is_open", "date_unparsed", "doc_count",
                    "nib_urls", "rfp_urls", "corrigendum_urls", "other_urls", "details"])
        for r in records:
            by_kind = lambda kinds: " ".join(d["url"] for d in r["documents"] if d["kind"] in kinds)
            w.writerow([r["nit"], r["title"], r["last_date"], r["is_open"], r["date_unparsed"], len(r["documents"]),
                        by_kind({"nib"}), by_kind({"rfp"}), by_kind({"corrigendum", "addendum"}),
                        by_kind({"boq", "other"}), json.dumps(r["details"], ensure_ascii=False)])
    artifacts += [json_path, csv_path]

complete = not failed
mcp_save({
    "status": "success" if complete else "incomplete",
    "workflow_complete": complete,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(records),
    "artifacts": artifacts,
    "scope": {"discovered": len(selected), "processed": len(records), "failed": len(failed)},
    "listed_total": len(tenders),
    "open_tenders": sum(1 for t in tenders if t["is_open"]),
    "documents_linked": sum(len(r["documents"]) for r in records),
    "failed": failed[:10],
    "run_id": RUN_ID,
    "download": [a.replace("/app/datasets/", "/files/") for a in artifacts],
})
