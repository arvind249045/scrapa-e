"""Read a tender document and every document nested inside it, as text.

Tender PDFs point to more files: GeM bid documents link the buyer's own PDFs, ATC and
scope-of-work files (PDF or DOCX), technical specifications and BOQ spreadsheets, and
those can link or embed further files. Starting from one URL this follows all of them,
breadth first, and returns the text of each.

What it follows
  - link annotations and plain-text URLs in PDFs, and hyperlinks in DOCX files
  - files embedded in PDFs (attachments), and every member of a ZIP archive
  - only links that look like documents: known GeM document paths, or a .pdf, .doc(x),
    .xls(x) or .zip ending. GeM's generic terms-and-conditions PDF, shared category lists,
    catalogue and SLA pages and mailto links are skipped.
What it reads
  - PDF (pymupdf), DOCX and XLSX (their XML, through zipfile), ZIP (each member), plain text.
    Old binary .doc and .xls and anything else are listed as unsupported. Scanned PDFs with
    no text layer are flagged, since there is no OCR engine here.
Limits: depth 3, 25 files, 25 MB a file. A file reached through two links is read once and
the second link is listed in its also_at. Everything is
read in memory; nothing is written to disk.

Library use: other scripts load this file with mcp_params returning {"_library": True} and
call read_bundle(url, session) and criteria_windows(text, budget). As a workflow it takes
params.urls and returns the bundles.
"""
import hashlib
import io
import re
import time
import zipfile
from collections import deque
from urllib.parse import urljoin, urlparse
from xml.etree import ElementTree

import requests
import urllib3

urllib3.disable_warnings()
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
MAX_DEPTH = 3
MAX_FILES = 25
MAX_BYTES = 25 * 1024 * 1024
DOC_EXT = re.compile(r"\.(pdf|docx?|xlsx?|zip|txt|csv)(?:$|[?#])", re.I)
FOLLOW = re.compile(
    r"bidplus\.gem\.gov\.in/(resources/upload_nas|bidding/bid/(downloadBuyerDoc|documentdownload|downloadCAApproval)|showbidDocument|showradocumentPdf)"
    r"|fulfilment\.gem\.gov\.in/contract/slafds"
    r"|mkp\.gem\.gov\.in/catalog_data/catalog_support_document", re.I)
SKIP = re.compile(
    r"^mailto:|admin\.gem\.gov\.in/apis/v1/gtc|assets-bg\.gem\.gov\.in/resources/upload/shared_doc"
    r"|downloadOmppdfile|showCatalogue|/bidsla/|javascript:", re.I)
URL_IN_TEXT = re.compile(r"https?://[^\s<>\"')\]]+", re.I)
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def session():
    s = requests.Session()
    s.verify = False
    s.headers["User-Agent"] = UA
    return s


def should_follow(url):
    if not url or SKIP.search(url):
        return False
    if not urlparse(url).scheme.startswith("http"):
        return False
    return bool(FOLLOW.search(url) or DOC_EXT.search(url))


def kind_of(data, name=""):
    head = data[:8]
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK"):
        try:
            names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        except zipfile.BadZipFile:
            return "unknown"
        if "word/document.xml" in names:
            return "docx"
        if "xl/workbook.xml" in names:
            return "xlsx"
        return "zip"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "ole"  # old .doc / .xls
    if head.lstrip()[:1] == b"<" or b"<html" in data[:500].lower():
        return "html"
    if re.search(r"\.(txt|csv)$", name, re.I):
        return "text"
    return "unknown"


def read_pdf(data):
    import fitz  # pymupdf
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        text = "\n".join(p.get_text() for p in doc)
        links = [l["uri"] for p in doc for l in p.get_links() if l.get("uri")]
        children = []
        for i in range(doc.embfile_count()):
            info = doc.embfile_info(i)
            children.append((info.get("filename") or f"embedded_{i}", doc.embfile_get(i)))
        for p in doc:
            for a in p.annots() or []:
                if a.type[0] == fitz.PDF_ANNOT_FILE_ATTACHMENT:
                    try:
                        children.append((a.file_info.get("filename", "attachment"), a.get_file()))
                    except Exception:
                        pass
        return text, links, children, doc.page_count
    finally:
        doc.close()


def read_docx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    root = ElementTree.fromstring(z.read("word/document.xml"))
    paras = []
    for p in root.iter(W_NS + "p"):
        t = "".join(n.text or "" for n in p.iter(W_NS + "t"))
        if t.strip():
            paras.append(t)
    links = []
    rels = "word/_rels/document.xml.rels"
    if rels in z.namelist():
        for r in ElementTree.fromstring(z.read(rels)):
            if r.get("TargetMode") == "External" and r.get("Target", "").startswith("http"):
                links.append(r.get("Target"))
    children = [(n, z.read(n)) for n in z.namelist() if n.startswith("word/embeddings/")]
    return "\n".join(paras), links, children, None


def read_xlsx(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ElementTree.fromstring(z.read("xl/sharedStrings.xml")).iter(S_NS + "si"):
            shared.append("".join(t.text or "" for t in si.iter(S_NS + "t")))
    lines = []
    for name in sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n)):
        for row in ElementTree.fromstring(z.read(name)).iter(S_NS + "row"):
            cells = []
            for c in row.iter(S_NS + "c"):
                v = c.find(S_NS + "v")
                if c.get("t") == "s" and v is not None:
                    cells.append(shared[int(v.text)])
                elif c.get("t") == "inlineStr":
                    cells.append("".join(t.text or "" for t in c.iter(S_NS + "t")))
                elif v is not None:
                    cells.append(v.text or "")
            if any(x.strip() for x in cells):
                lines.append(" | ".join(cells))
    return "\n".join(lines), [], [], None


def read_zip(data):
    z = zipfile.ZipFile(io.BytesIO(data))
    children = [(n, z.read(n)) for n in z.namelist() if not n.endswith("/") and z.getinfo(n).file_size <= MAX_BYTES]
    return "", [], children, None


def fetch(s, url):
    last = None
    for attempt in range(3):
        try:
            r = s.get(url, timeout=90, stream=True)
            r.raise_for_status()
            data = b""
            for chunk in r.iter_content(1 << 16):
                data += chunk
                if len(data) > MAX_BYTES:
                    raise ValueError("file over 25 MB")
            name = ""
            m = re.search(r'filename="?([^";]+)', r.headers.get("content-disposition", ""))
            if m:
                name = m.group(1)
            return data, name or urlparse(url).path.rsplit("/", 1)[-1] or url
        except ValueError:
            raise
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise last


CRITERIA = re.compile(
    r"eligibility criteri|pre[- ]?qualification|minimum (average )?(annual )?turnover|annual turnover|average turnover"
    r"|years of experience|experience (of|in)|similar (work|project|service|assignment|solution)|net ?worth"
    r"|work orders?|completion certificate|empanel|cmmi|iso ?\d{4,5}", re.I)
CRITERIA_TABLE = re.compile(r"bidder eligibility|annexure.{0,25}eligib|complied\s*\(y/n\)|qualification criteria", re.I)
TOC_LINE = re.compile(r"-{5,}|\.{6,}")
AMOUNTS = re.compile(r"\b(rs\.?|inr|crores?|lakhs?|years?|months?)\b|₹|\d{2,}", re.I)


def criteria_windows(text, budget, before=300, after=900, per_window=1100):
    """The passages of a long document most likely to state eligibility rules. Regions around
    criteria phrases (table-of-contents lines skipped) are cut into chunks of about
    per_window characters, each chunk is scored on its criteria phrases, amounts and years and
    on looking like a criteria table, and the best chunks are returned flattened to
    single-spaced text, in document order, within budget."""
    spans = []
    for m in CRITERIA.finditer(text):
        ls = text.rfind("\n", 0, m.start()) + 1
        le = text.find("\n", m.end())
        if TOC_LINE.search(text[ls:le if le > 0 else None]):
            continue
        spans.append([max(0, m.start() - before), min(len(text), m.end() + after)])
    merged = []
    for a, b in sorted(spans):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    raw_step = int(per_window * 1.5)  # raw text shrinks when its whitespace is collapsed
    chunks = []
    for a, b in merged:
        for c in range(a, b, raw_step):
            w = text[c:min(b, c + raw_step)]
            hits = len(CRITERIA.findall(w))
            if not hits:
                continue
            score = 2 * hits + min(len(AMOUNTS.findall(w)), 15) / 2 + (6 if CRITERIA_TABLE.search(w) else 0)
            chunks.append((score, c, w))
    picked, used = [], 0
    for score, c, w in sorted(chunks, key=lambda x: -x[0]):
        if used >= budget:
            break
        flat = re.sub(r"\s+", " ", w).strip()[: min(per_window, budget - used)]
        picked.append((c, flat))
        used += len(flat) + 5
    return "\n...\n".join(t for _, t in sorted(picked))


def read_bundle(root_url, s=None, max_files=MAX_FILES, max_depth=MAX_DEPTH, root_bytes=None):
    """Returns a list of documents, root first: url, name, kind, depth, parent, pages,
    chars, text, error. `url` is empty for files that only exist inside another file."""
    s = s or session()
    queue = deque([(root_url, None, 0, root_bytes, None)])
    seen_urls, by_hash, docs = set(), {}, []
    while queue and len(docs) < max_files:
        url, parent, depth, data, name = queue.popleft()
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
        rec = {"url": url or "", "name": name or "", "kind": "", "depth": depth, "parent": parent or "",
               "pages": None, "chars": 0, "text": "", "error": "", "also_at": []}
        try:
            if data is None:
                data, fetched_name = fetch(s, url)
                rec["name"] = rec["name"] or fetched_name
            digest = hashlib.sha1(data).hexdigest()
            if digest in by_hash:
                # the same file under another link: note the link, read it once
                if url and url != by_hash[digest]["url"]:
                    by_hash[digest]["also_at"].append(url)
                continue
            by_hash[digest] = rec
            kind = kind_of(data, rec["name"])
            rec["kind"] = kind
            links, children = [], []
            if kind == "pdf":
                text, links, children, rec["pages"] = read_pdf(data)
                links += URL_IN_TEXT.findall(text)
                if rec["pages"] and len(text.strip()) < 20 * rec["pages"]:
                    rec["error"] = "scanned PDF, no text layer (needs OCR)"
            elif kind == "docx":
                text, links, children, _ = read_docx(data)
                links += URL_IN_TEXT.findall(text)
            elif kind == "xlsx":
                text, _, _, _ = read_xlsx(data)
            elif kind == "zip":
                text, _, children, _ = read_zip(data)
            elif kind == "text":
                text = data.decode("utf-8", "ignore")
            else:
                text = ""
                if kind in ("ole", "unknown"):
                    rec["error"] = "unsupported file type"
                elif kind == "html" and depth > 0:
                    continue  # a document link that turned out to be a web page
            rec["text"] = text
            rec["chars"] = len(text)
            docs.append(rec)
            if depth < max_depth:
                me = url or f"{parent} > {rec['name']}"
                for link in dict.fromkeys(urljoin(url or "", l.strip().rstrip(".,;")) for l in links):
                    if should_follow(link) and link not in seen_urls:
                        queue.append((link, me, depth + 1, None, None))
                for child_name, child_bytes in children:
                    if child_bytes and len(child_bytes) <= MAX_BYTES:
                        queue.append((None, me, depth + 1, child_bytes, child_name))
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            docs.append(rec)
    return docs


P = mcp_params({}) or {}
if not P.get("_library"):
    import json
    import os
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone

    urls = [u for u in (P.get("urls") or []) if isinstance(u, str) and u.startswith("http")][:10]
    if not urls:
        raise ValueError("pass urls, a list of document URLs")
    text_cap = int(P.get("text_cap", 4000))
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def one(u):
        docs = read_bundle(u)
        for d in docs:
            d["criteria"] = criteria_windows(d["text"], 2000)
            d["text"] = d["text"][:text_cap]
        return {"root": u, "documents": docs}

    with ThreadPoolExecutor(max_workers=min(4, len(urls))) as ex:
        bundles = list(ex.map(one, urls))
    out_dir = "/app/datasets/govt-tenders-bundles"
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "last_bundle.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(bundles, fh, ensure_ascii=False)
    failed = sum(1 for b in bundles if not b["documents"] or (b["documents"][0]["error"] and not b["documents"][0]["kind"]))
    mcp_save({
        "status": "success", "workflow_complete": True, "source_fetched_at": started,
        "records_written": sum(len(b["documents"]) for b in bundles), "artifacts": [path],
        "scope": {"discovered": len(urls), "processed": len(urls) - failed, "failed": failed},
        "bundles": [{"root": b["root"], "files": len(b["documents"]),
                     "documents": [{**{k: d[k] for k in ("name", "kind", "depth", "pages", "chars", "url", "also_at", "parent", "error")},
                                    "criteria_chars": len(d["criteria"])}
                                   for d in b["documents"]]} for b in bundles],
    })
