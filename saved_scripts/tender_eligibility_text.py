"""Fetch eligibility text for a small batch of tenders, so an LLM can judge fit.

Input: params.rows, a list of ledger rows (lead_key, engine, site_url, link, tender_id,
organisation, title). Output: one result per row with `method`, `fields` (EMD, fees,
experience, turnover and similar, when found) and `text` (English eligibility text,
capped at max_chars).

How each source is read:
  gem      bid PDF from the row's link plus every file it links or embeds (buyer documents,
           ATC, scope of work, specifications, BOQs), read through document_bundle_text in
           memory (no file is written).
  nic      GePNIC portal: Tenders by Organisation -> the organisation's list -> the
           tender's detail page. Document downloads on GePNIC are captcha-gated, so only
           the detail page is read (EMD, fees, PQ note, pre-bid, tenderer class, documents).
  other    the row's link: a PDF is parsed in memory, an HTML page is reduced to text.
A row that cannot be read comes back with ok=false and an error, never dropped.
"""
import json, os, re, time, urllib3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import fitz
import requests
from bs4 import BeautifulSoup

urllib3.disable_warnings()
P = mcp_params() or {}
ROWS = list(P.get("rows") or [])[: int(P.get("max_rows", 40))]
MAX_CHARS = int(P.get("max_chars", 12000))
WORKERS = min(int(P.get("workers", 4)), 6)
OUT_DIR = "/app/datasets/govt-tenders/eligibility"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
KEYS = re.compile(r"turnover|experience|eligib|pre[- ]?qualif|similar (work|service|project)|net ?worth|"
                  r"certif|empanel|consorti|blacklist|debar|emd|bid security|iso ?\d|cmmi|oem|mse|startup", re.I)
RUPEE = "₹"


def session():
    s = requests.Session()
    s.verify = False
    s.headers["User-Agent"] = UA
    return s


def get(s, url, timeout=60):
    last = None
    for attempt in range(3):
        try:
            r = s.get(url, timeout=timeout)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise last


def english(text):
    """GeM PDFs are bilingual and the Hindi extracts as noise; keep the English lines."""
    out = []
    for line in text.splitlines():
        a = "".join(ch for ch in line if 32 <= ord(ch) < 127 or ch == RUPEE)
        a = re.sub(r"^[^A-Za-z0-9(" + RUPEE + r"]+", "", a).strip()
        if re.search(r"[A-Za-z0-9]{2,}", a):
            out.append(a)
    return "\n".join(out)


def focus(text, head=4500):
    """The opening block plus windows around eligibility words further down."""
    if len(text) <= MAX_CHARS:
        return text
    parts, end = [text[:head]], head
    for m in KEYS.finditer(text, head):
        if m.start() < end:
            continue
        a, b = max(end, m.start() - 250), m.start() + 650
        parts.append(text[a:b])
        end = b
        if sum(map(len, parts)) >= MAX_CHARS:
            break
    return "\n...\n".join(parts)[:MAX_CHARS]


def after(text, label, n=1):
    """Value lines that follow a label line in extracted text. Label lines are short, which
    keeps a label quoted inside a long disclaimer sentence from matching."""
    lines = text.splitlines()
    for i, l in enumerate(lines):
        if len(l) <= 70 and re.search(label, l, re.I):
            vals = [x for x in lines[i + 1:i + 6] if x.strip()][:n]
            return " ".join(vals).strip()
    return ""


def pdf_text(content):
    doc = fitz.open(stream=content, filetype="pdf")
    try:
        return "\n".join(p.get_text() for p in doc), doc.page_count
    finally:
        doc.close()


def load_bundle_reader():
    """read_bundle() from the saved document_bundle_text workflow, loaded as a library."""
    path = "/app/datasets/scripts/document_bundle_text.py"
    ns = {"__name__": "document_bundle_lib", "mcp_params": lambda default=None: {"_library": True},
          "mcp_save": lambda data: None}
    with open(path, encoding="utf-8") as fh:
        exec(compile(fh.read(), path, "exec"), ns)
    return ns["read_bundle"], ns["criteria_windows"]


read_bundle, criteria_windows = load_bundle_reader()
MAX_FILES = int(P.get("max_files", 25))


def bundle_summary(docs):
    """Every file in the bundle, for the caller to list or link."""
    return [{"name": d["name"], "kind": d["kind"], "pages": d["pages"], "depth": d["depth"],
             "url": d["url"], "also_at": d.get("also_at", []), "parent": d["parent"], "error": d["error"]}
            for d in docs]


def bundle_text(docs, root_text, root_head=2000):
    """The root document's opening block and its eligibility passages, then the eligibility
    passages of every nested file, each marked with the file it came from. Long RFPs are
    reduced to the passages that state criteria (the qualification section, the eligibility
    annexure), not their abbreviation lists or tables of contents."""
    head = root_text[:root_head]
    parts = [head]
    budget = MAX_CHARS - len(head)
    rest = root_text[root_head:]
    if rest and budget > 0:
        w = criteria_windows(rest, min(700, budget // 4))
        if w:
            parts.append("\n...\n" + w)
            budget -= len(w) + 5
    nested = [d for d in docs[1:] if d["text"].strip()]
    # files with the most criteria language first, so the RFP and ATC are never crowded out
    nested.sort(key=lambda d: -len(criteria_windows(english(d["text"]), 4000)))
    for d in nested:
        if budget <= 200:
            break
        t = english(d["text"])
        w = criteria_windows(t, min(3500, budget))
        if not w and d["kind"] == "xlsx":
            w = re.sub(r"\s+", " ", t[:600])
        if w:
            piece = f"\n\n[{d['name'] or d['url']}]\n{w}"
            parts.append(piece[:budget])
            budget -= len(piece)
    scanned = [d["name"] or d["url"] for d in docs if "scanned" in (d.get("error") or "")]
    if scanned:
        parts.append("\n\n[Not readable, scanned without text: " + "; ".join(scanned)[:300] + "]")
    return "".join(parts)[: MAX_CHARS + 350]


GEM_PATTERNS = {
    "min_avg_turnover": r"Minimum Average Annual Turnover of the\s*bidder.{0,40}?([\d.,]+\s*Lakh\s*\(s\)|[\d.,]+\s*Crore)",
    "years_experience": r"Years of Past Experience Required.{0,60}?(\d+\s*Year)",
    "oem_turnover": r"OEM Average Turnover.{0,60}?([\d.,]+\s*Lakh\s*\(s\)|[\d.,]+\s*Crore)",
    "past_performance_pct": r"Past Performance\s*[^A-Za-z0-9]{0,30}?(\d+\s*%)",
    "mse_turnover_relaxation": r"MSE\s+Relaxation for (?:Years Of Experience and )?Turnover\W{0,20}\b(Yes|No)\b",
    "startup_turnover_relaxation": r"Startup\s+Relaxation for (?:Years Of\s+Experience and )?Turnover\W{0,20}\b(Yes|No)\b",
    "mse_experience_exemption": r"MSE Exemption for Years of Experience(?: and Turnover)?\W{0,20}\b(Yes|No)\b",
    "startup_experience_exemption": r"Startup Exemption for Years of Experience(?: and Turnover)?\W{0,20}\b(Yes|No)\b",
    "emd_amount": r"EMD Amount\W{0,20}([\d,]+)",
    "epbg_percent": r"ePBG Percentage\s*\(%\)\W{0,20}([\d.]+)",
    "estimated_value": r"Estimated Bid Value\W{0,20}([\d,.]+)",
    "evaluation_method": r"Evaluation Method.{0,20}?((?:Total value|Item|Group|Consignee|Schedule)\s*wise evaluation)",
    "documents_required": r"Document required\s*from seller\W{0,20}(.{5,300}?)(?=\s*\*?In case|\s*Do you want|\s*Bid to RA|\s*Minimum number|\s*Number of days|$)",
}


def read_gem(row):
    docs = read_bundle(row["link"], session(), max_files=MAX_FILES)
    if not docs or docs[0]["kind"] != "pdf":
        err = docs[0]["error"] if docs else "nothing fetched"
        raise RuntimeError(f"GeM link did not return a PDF ({err or docs[0]['kind']})")
    pages = docs[0]["pages"]
    txt = english(docs[0]["text"])
    flat = " ".join(txt.splitlines())
    fields = {}
    for k, pat in GEM_PATTERNS.items():
        m = re.search(pat, flat, re.I)
        if m:
            fields[k] = m.group(1).strip()
    fields["bid_end"] = after(txt, r"Bid End Date/Time")
    fields["type_of_bid"] = after(txt, r"Type of Bid")
    fields["contract_period"] = after(txt, r"^Contract Period")
    m = re.search(r"Item Category\s+(.+?)\s+(?:\(\s*/\s*)?(?:Similar Category|Contract Period|Years of Past)", flat)
    if m:
        fields["item_category"] = m.group(1).strip()[:200]
    return {"method": "gem_pdf", "pages": pages, "fields": {k: v for k, v in fields.items() if v},
            "documents": bundle_summary(docs), "text": bundle_text(docs, txt)}


def nic_base(row):
    u = row.get("site_url") or row.get("link") or ""
    if re.search(r"/(nicgep|eprocure)/app/?$", u):
        return [u.rstrip("/")]
    p = urlparse(u)
    host = f"{p.scheme or 'https'}://{p.netloc or p.path}"
    return [host + "/nicgep/app", host + "/eprocure/app"]


def norm(x):
    return re.sub(r"\W+", " ", x or "").strip().lower()


def read_nic(row):
    tid, org_name = row.get("tender_id", ""), (row.get("organisation") or "").strip()
    if not tid:
        raise RuntimeError("NIC row has no tender_id")
    last = None
    for base in nic_base(row):
        s = session()
        try:
            soup = BeautifulSoup(get(s, base + "?page=FrontEndTendersByOrganisation&service=page").text, "html.parser")
        except Exception as e:
            last = e
            continue
        orgs = []
        for tr in soup.find_all("tr"):
            tds = tr.find_all("td")
            a = tr.find("a", href=True)
            if len(tds) >= 3 and a and re.fullmatch(r"\d+", tds[-1].get_text(strip=True)):
                orgs.append((tds[1].get_text(" ", strip=True), urljoin(base, a["href"])))
        if not orgs:
            last = RuntimeError(f"{base}: no organisation list")
            continue
        cands = [h for n, h in orgs if norm(n) == norm(org_name)] or \
                [h for n, h in orgs if norm(org_name) and (norm(org_name) in norm(n) or norm(n) in norm(org_name))]
        if not cands:
            raise RuntimeError(f"organisation '{org_name}' not listed on {base} (tender may have closed)")
        det_url = None
        for org_url in cands[:3]:
            url, pages = org_url, 0
            while url and not det_url and pages < 40:
                page = BeautifulSoup(get(s, url).text, "html.parser")
                tbl = page.find("table", id="table")
                for tr in (tbl.find_all("tr") if tbl else []):
                    if tid in tr.get_text(" ", strip=True):
                        tds = tr.find_all("td")
                        a = (tds[4].find("a", href=True) if len(tds) > 4 else None) or tr.find("a", href=True)
                        det_url = urljoin(base, a["href"])
                        break
                nxt = next((x["href"] for x in page.find_all("a", href=True)
                            if re.match(r"^\s*next\b", x.get_text(" ", strip=True), re.I)), None)
                url, pages = (urljoin(base, nxt) if nxt else None), pages + 1
            if det_url:
                break
        if not det_url:
            raise RuntimeError(f"tender {tid} not found under '{org_name}' (closed or moved)")
        text = BeautifulSoup(get(s, det_url).text, "html.parser").get_text("\n", strip=True)
        a, b = text.find("Tender Details"), text.find("Tender Inviting Authority")
        body = text[a if a >= 0 else 0: (b + 200) if b > 0 else None]
        fields = {
            "emd_amount": after(body, r"^EMD Amount"),
            "emd_exemption_allowed": after(body, r"^EMD Exemption Allowed"),
            "tender_fee": after(body, r"^Tender Fee in"),
            "processing_fee": after(body, r"^Processing Fee in"),
            "tender_value": after(body, r"^Tender Value in"),
            "pre_qualification": after(body, r"^NDA/Pre Qualification"),
            "tenderer_class": after(body, r"^Tenderer Class"),
            "tender_category": after(body, r"^Tender Category"),
            "form_of_contract": after(body, r"^Form Of Contract"),
            "period_of_work_days": after(body, r"^Period Of Work"),
            "location": after(body, r"^Location"),
            "prebid_meeting": after(body, r"^Pre Bid Meeting Date"),
            "bid_submission_end": after(body, r"^Bid Submission End Date"),
            "bid_opening": after(body, r"^Bid Opening Date"),
            "documents": ", ".join(sorted(set(re.findall(r"[\w\-. ]+\.(?:pdf|xlsx?|docx?|zip|rar)\b", body, re.I))))[:400],
        }
        return {"method": "nic_detail_page",
                "fields": {k: v for k, v in fields.items() if v},
                "note": "GePNIC documents (RFP, NIT) are captcha-gated; turnover and experience rules are inside them.",
                "text": body[:MAX_CHARS]}
    raise RuntimeError(f"portal unreachable: {last!r}"[:300])


def read_link(row):
    link = row.get("link") or ""
    if not link.startswith("http"):
        raise RuntimeError("row has no direct document link")
    s = session()
    r = get(s, link, 90)
    if r.content[:4] == b"%PDF" or r.content[:2] == b"PK":
        # A document: read it and everything it links or embeds.
        docs = read_bundle(link, s, max_files=MAX_FILES, root_bytes=r.content)
        root = english(docs[0]["text"]) if docs else ""
        return {"method": "link_pdf" if r.content[:4] == b"%PDF" else "link_document",
                "pages": docs[0]["pages"] if docs else None, "fields": {},
                "documents": bundle_summary(docs), "text": bundle_text(docs, root, root_head=1500)}
    text = BeautifulSoup(r.text, "html.parser").get_text("\n", strip=True)
    return {"method": "link_html", "fields": {}, "text": focus(text)}


def work(row):
    base = {"lead_key": row.get("lead_key", ""), "tender_id": row.get("tender_id", ""), "title": row.get("title", "")}
    eng = (row.get("engine") or "").lower()
    link = row.get("link") or ""
    try:
        if "gem" in eng or "bidplus.gem.gov.in/show" in link:
            res = read_gem(row)
        elif "nic_gep" in eng or "cppp" in eng:
            res = read_nic(row)
        else:
            res = read_link(row)
        return {**base, "ok": True, **res}
    except Exception as e:
        return {**base, "ok": False, "method": "failed", "fields": {}, "text": "", "error": str(e)[:300]}


started = datetime.now(timezone.utc).isoformat()
with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    results = list(ex.map(work, ROWS))
os.makedirs(OUT_DIR, exist_ok=True)
path = os.path.join(OUT_DIR, "latest.json")
with open(path, "w", encoding="utf-8") as fh:
    json.dump({"fetched_at": started, "results": results}, fh, ensure_ascii=False)
failed = sum(not r["ok"] for r in results)
mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": started,
    "records_written": len(results),
    "artifacts": [path],
    "scope": {"discovered": len(ROWS), "processed": len(results) - failed, "failed": failed},
    "by_method": {m: sum(r["method"] == m for r in results) for m in {r["method"] for r in results}},
    "results": [{**r, "text": r["text"][:1500]} if P.get("_preview") else r for r in results],
})
