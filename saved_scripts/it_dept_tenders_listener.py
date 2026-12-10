"""IT-department tender listener: the central/state IT bodies the generic page
listener could not read, each with its own real data source.

Why this exists: MeitY, UIDAI, CERT-In, NIELIT and HARTRON were all routed to
html_tender_page_listener, which harvests anchor text. Four of them have no usable
anchors, so it wrote 0-row ledgers and reported success. The real sources are:

  certin  Java servlet frameset. The tender page is pageid=TENDERLIST, NOT the
          pageid=PUBTENDERS the router was configured with (that returns 0 bytes).
          Needs a session cookie from the homepage first.
  meity   Next.js over WordPress. Real REST API at /cms/wp-json/wp/v2/tenders_post
          (custom post type). Authoritative but currently X-WP-Total: 0.
  uidai   Next.js SSR + MUI. No XHR to intercept; tender cards only exist in the
          rendered DOM, so this one genuinely needs the browser. Paginated through
          /en/tenders?page=N&limit=10.

Ledger schema deliberately matches the existing page-listener family
(key, site, title, url, context, dates, first_seen, last_seen, status) so
tender_opportunity_filter reads these with no change.

Params:
  sources   list from ["certin", "meity", "uidai"]. Default all three.
  max_pages UIDAI pagination cap. Default 10.
  write_csv default true. Set false when a router reads rows inline.
  inline_limit rows returned inline. Default 100.
"""
import csv, json, os, re, warnings
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup
warnings.filterwarnings("ignore")

P = mcp_params({})
SOURCES = [s.lower() for s in (P.get("sources") or ["certin", "meity", "uidai"])]
MAX_PAGES = int(P.get("max_pages", 10))
WRITE_CSV = bool(P.get("write_csv", True))
INLINE_LIMIT = int(P.get("inline_limit", 100))
ROOT = "/app/datasets"
GT = os.path.join(ROOT, "govt-tenders")
NOW = datetime.now(timezone.utc)
STAMP = NOW.isoformat(timespec="seconds")
PROXY = os.environ.get("SCRAPA_EGRESS_PROXY")
PX = {"http": PROXY, "https": PROXY} if PROXY else None
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36")
H = {"User-Agent": UA, "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
     "Accept-Language": "en-IN,en;q=0.9"}
FIELDS = ["key", "site", "title", "url", "context", "dates", "first_seen", "last_seen", "status"]

META = {
    "certin": {"slug": "www_cert_in_org_in_s2cmainservlet", "site": "CERT-In"},
    "meity":  {"slug": "www_meity_gov_in_tenders",
               "site": "Ministry of Electronics and Information Technology (MeitY)"},
    "uidai":  {"slug": "uidai_gov_in_en_tenders",
               "site": "Unique Identification Authority of India (UIDAI)"},
}

def norm(s):
    return re.sub(r"\s+", " ", (s or "")).strip()

def mkkey(site, title, url):
    import hashlib
    basis = f"{site}|{norm(title).lower()[:160]}|{(url or '')[:160]}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]

# ---------------- CERT-In ----------------
def fetch_certin():
    s = requests.Session(); s.verify = False
    s.get("https://www.cert-in.org.in/", timeout=45, proxies=PX, headers=H)
    url = "https://www.cert-in.org.in/s2cMainServlet?pageid=TENDERLIST"
    r = s.get(url, timeout=60, proxies=PX,
              headers={**H, "Referer": "https://www.cert-in.org.in/"})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    rows, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        txt = norm(a.get_text(" ", strip=True))
        if not txt or len(txt) < 6:
            continue
        # A tender entry on this page is a numbered item, a GeM bid link, or a
        # GeM bidding PDF. Everything else here is sidebar advisories and nav.
        is_tender = (re.match(r"^\d+\s*[.)]", txt)
                     or re.search(r"gem[-_]?bidding|bidplus\.gem\.gov\.in", href, re.I)
                     or re.search(r"\btender|corrigend|\bnit\b|\brfp\b|\beoi\b", txt, re.I))
        if not is_tender:
            continue
        if re.fullmatch(r"(?i)tender", txt):       # the nav link to this same page
            continue
        # The page repeats each bid as a bare URL in the link text; that is the same
        # tender as the numbered row above it, not a second one.
        if re.match(r"^https?://", txt, re.I):
            continue
        full = href if href.startswith("http") else \
            ("https://www.cert-in.org.in" + (href if href.startswith("/") else "/" + href))
        title = re.sub(r"^\d+\s*[.)]\s*", "", txt)
        k = (title.lower(), full)
        if k in seen:
            continue
        seen.add(k)
        rows.append({"title": title[:400], "url": full, "context": "CERT-In tender list",
                     "dates": ""})
    return rows, url

# ---------------- MeitY ----------------
def fetch_meity():
    base = "https://www.meity.gov.in/cms/wp-json/wp/v2/tenders_post"
    rows, page, total = [], 1, None
    while page <= 20:
        r = requests.get(base, timeout=60, verify=False, proxies=PX, headers=H,
                         params={"per_page": 100, "page": page,
                                 "acf_format": "standard",
                                 "_fields": "id,date,slug,link,title,acf"})
        if r.status_code == 400:
            break
        r.raise_for_status()
        if total is None:
            total = r.headers.get("X-WP-Total")
        batch = r.json()
        if not isinstance(batch, list) or not batch:
            break
        for it in batch:
            acf = it.get("acf") or {}
            title = norm((it.get("title") or {}).get("rendered") or acf.get("title") or "")
            pdf = acf.get("pdf")
            link = ""
            if isinstance(pdf, dict):
                link = pdf.get("url") or ""
            link = link or it.get("link") or ""
            dates = acf.get("file_date") or (it.get("date") or "")[:10]
            if not title:
                continue
            rows.append({"title": title[:400], "url": link, "dates": dates,
                         "context": norm(acf.get("select_documents_type") or "tenders_post")})
        if len(batch) < 100:
            break
        page += 1
    return rows, total

# ---------------- UIDAI ----------------
UIDAI_JS = r"""() => {
  const out = [];
  const all = Array.from(document.querySelectorAll('div,li,article,section'));
  const marks = all.filter(e => /Doc Type/i.test(e.innerText || '')
                                && (e.innerText || '').length < 900);
  const leaves = marks.filter(e => !marks.some(o => o !== e && e.contains(o)));
  leaves.forEach(leaf => {
    let node = leaf, card = null;
    for (let i = 0; i < 6 && node; i++) {
      node = node.parentElement;
      if (!node) break;
      const t = node.innerText || '';
      if (t.split('\n').filter(x => x.trim()).length >= 3 && t.length < 1200) { card = node; break; }
    }
    const txt = ((card || leaf).innerText || '');
    const lines = txt.split('\n').map(s => s.trim()).filter(Boolean)
                     .filter(s => !/^Download$/i.test(s));
    const docIdx = lines.findIndex(s => /Doc Type/i.test(s));
    const title = docIdx > 0 ? lines[0] : '';
    const category = docIdx > 1 ? lines[docIdx - 1] : '';
    const meta = docIdx >= 0 ? lines.slice(docIdx).join(' ') : '';
    const up = meta.match(/Uploaded\s*On:\s*([0-9]{2}-[0-9]{2}-[0-9]{4})/i);
    const a = (card || leaf).querySelector('a[href]');
    if (title) out.push({ title, category, meta,
                          dates: up ? up[1] : '',
                          href: a ? a.getAttribute('href') : '' });
  });
  return out;
}"""

def fetch_uidai():
    rows, pages_read = [], 0
    page_obj, done = mcp_new_page()
    try:
        for pno in range(0, MAX_PAGES):
            url = f"https://uidai.gov.in/en/tenders?page={pno}&limit=10"
            page_obj.goto(url, timeout=90000, wait_until="domcontentloaded")
            try:
                page_obj.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
            page_obj.wait_for_timeout(3500)
            cards = page_obj.evaluate(UIDAI_JS) or []
            pages_read += 1
            if not cards:
                break
            before = len(rows)
            for c in cards:
                href = c.get("href") or ""
                full = href if href.startswith("http") else (
                    "https://uidai.gov.in" + href if href.startswith("/") else url)
                rows.append({"title": norm(c.get("title"))[:400],
                             "url": full,
                             "context": norm(c.get("category")) or "UIDAI tenders",
                             "dates": c.get("dates") or ""})
            # stop when a page adds nothing new
            titles = {r["title"] for r in rows[:before]}
            if before and all(r["title"] in titles for r in rows[before:]):
                rows = rows[:before]
                break
    finally:
        done()
    return rows, pages_read

# ---------------- ledger merge ----------------
def merge(slug, site, rows):
    d = os.path.join(GT, "pages", slug, "state")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "ledger.csv")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                if r.get("key"):
                    old[r["key"]] = r
    new_rows, cur = [], set()
    for r in rows:
        k = mkkey(site, r["title"], r.get("url"))
        cur.add(k)
        rec = {"key": k, "site": site, "title": r["title"], "url": r.get("url", ""),
               "context": r.get("context", ""), "dates": r.get("dates", ""),
               "last_seen": STAMP, "status": "listed"}
        if k in old:
            rec["first_seen"] = old[k].get("first_seen") or STAMP
        else:
            rec["first_seen"] = STAMP
            new_rows.append(rec)
        old[k] = rec
    for k, r in old.items():
        if k not in cur and r.get("status") == "listed":
            r["status"] = "removed"
    if WRITE_CSV:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(old.values())
        os.replace(tmp, path)
    return path, len(old), new_rows

FETCH = {"certin": fetch_certin, "meity": fetch_meity, "uidai": fetch_uidai}
per_source, all_new, errors = [], [], 0
for src in SOURCES:
    if src not in FETCH:
        per_source.append({"source": src, "status": "error", "error": "unknown source"})
        errors += 1
        continue
    e = {"source": src, "site": META[src]["site"]}
    try:
        rows, extra = FETCH[src]()
        path, total, new_rows = merge(META[src]["slug"], META[src]["site"], rows)
        e.update(status="success", scraped=len(rows), ledger_rows=total,
                 new_count=len(new_rows), ledger=path, detail=extra)
        all_new.extend(new_rows)
    except Exception as ex:
        e.update(status="error", error=f"{type(ex).__name__}: {str(ex)[:250]}")
        errors += 1
    per_source.append(e)

mcp_save({
    "status": "success" if errors == 0 else "partial",
    "workflow_complete": errors == 0,
    "source_fetched_at": STAMP,
    "records_written": sum(e.get("ledger_rows", 0) for e in per_source),
    "artifacts": [e["ledger"] for e in per_source if e.get("ledger")],
    "scope": {"discovered": len(SOURCES), "processed": len(SOURCES) - errors, "failed": errors},
    "as_of": STAMP,
    "new_count": len(all_new),
    "per_source": per_source,
    "new_rows": [{k: r[k] for k in ("site", "title", "dates", "url")}
                 for r in all_new[:INLINE_LIMIT]],
    "download": [e["ledger"].replace("/app/datasets/", "/files/")
                 for e in per_source if e.get("ledger")],
})
