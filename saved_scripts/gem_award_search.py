"""Search GeM's closed bids by keywords and return what they were awarded at.

Built to be called as an agent tool, one call per question: "what did similar contracts
go for?". It searches GeM's public bid archive (about 5.9 million bids) with each keyword,
keeps closed bids whose title really contains the keyword, opens each bid's public result
page and returns the financial evaluation: every qualified seller's total price and rank
(L1, L2, ...), plus participation, the buyer and the contract duration.

Efficient by design:
  - GeM matches multi-word searches on ANY word, so phrases are sent quoted and every title
    is checked here too (all words of the keyword must appear).
  - Listing pages per keyword are capped (pages_per_keyword, 10 bids a page), newest first.
  - A result page is fetched once. Final results (priced, cancelled, or closed long enough
    that nothing will change) are cached by bid id in govt-tenders-awards/cache.json, so
    repeat questions cost only the listing calls.
NIC and CPPP award data sits behind a captcha and is not used.

Params
  keywords            list of strings, required, e.g. ["chatbot", "voice bot", "conversational AI"]
  years               only bids that closed within this many years (default 3)
  max_results         bids returned, priced ones first (default 15)
  pages_per_keyword   listing pages read per keyword (default 5)
  only_priced         return only bids with a financial result (default false)
  eligibility         also read each returned bid's PDF for its criteria (default true): turnover,
                      years of experience, OEM turnover, past performance, MSE and startup
                      relaxations, EMD, ePBG, documents required, and the buyer's own terms.
                      Nested files the bid document links or embeds (buyer terms, scope of work,
                      specifications, BOQs) are read too, through document_bundle_text.
                      Files are parsed in memory and never saved; the criteria are cached.

Output: results[] (bid_number, title, buyer, closed_on, status, contract_duration, sellers,
qualified, l1_seller, l1_price, winner_rank, prices[], result_url, contract_url, document_url, eligibility,
keyword) and a summary with the count, and the min, median and max L1 price across the
priced results.
"""
import fcntl
import json
import os
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

P = mcp_params({}) or {}
KEYWORDS = [k.strip() for k in (P.get("keywords") or []) if isinstance(k, str) and k.strip()]
if isinstance(P.get("keywords"), str):
    KEYWORDS = [k.strip() for k in re.split(r"[,;\n]", P["keywords"]) if k.strip()]
if not KEYWORDS:
    raise ValueError("pass keywords, a list of search terms")
KEYWORDS = KEYWORDS[:8]
YEARS = float(P.get("years", 3))
MAX_RESULTS = int(P.get("max_results", 15))
PAGES = min(int(P.get("pages_per_keyword", 5)), 20)
ONLY_PRICED = bool(P.get("only_priced", False))
WITH_ELIGIBILITY = bool(P.get("eligibility", True))
WORKERS = 6

BASE = "https://bidplus.gem.gov.in"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
CACHE_DIR = "/app/datasets/govt-tenders-awards"
CACHE = os.path.join(CACHE_DIR, "cache.json")
PARSER = 5  # cached records from another parser version are re-read
NOW = datetime.now(timezone.utc)
OLDEST = NOW - timedelta(days=365 * YEARS)

s = requests.Session()
s.headers["User-Agent"] = UA


def token():
    for attempt in range(3):
        try:
            html = s.get(BASE + "/all-bids", timeout=60).text
            m = re.search(r"csrf_bd_gem_nk['\"]?\s*[:=,]\s*['\"]([0-9a-f]{16,})", html)
            return m.group(1) if m else s.cookies.get("csrf_gem_cookie", "")
        except Exception:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("GeM all-bids page unreachable")


TOKEN = token()


def listing(query, page):
    payload = {"page": page, "param": {"searchBid": query, "searchType": "fullText"},
               "filter": {"bidStatusType": "completed", "byType": "all", "highBidValue": "",
                          "byEndDate": {"from": "", "to": ""}, "sort": "Bid-End-Date-Latest"}}
    for attempt in range(3):
        try:
            r = s.post(BASE + "/all-bids-data",
                       data={"payload": json.dumps(payload), "csrf_bd_gem_nk": TOKEN},
                       headers={"X-Requested-With": "XMLHttpRequest", "Referer": BASE + "/all-bids"}, timeout=60)
            j = r.json()
            if "response" not in j:
                return []  # GeM answers {"code": 404, "message": "No data found"} for no hits
            return j["response"]["response"].get("docs") or []
        except Exception:
            time.sleep(2 * (attempt + 1))
    return []


def first(d, k):
    v = d.get(k)
    return (v[0] if isinstance(v, list) and v else v) or ""


def words(keyword):
    return [w for w in re.findall(r"[a-z0-9]+", keyword.lower()) if len(w) >= 2]


def title_matches(title, keyword):
    t = title.lower()
    return all(re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", t) for w in words(keyword))


# ---- 1. Find closed bids whose titles match -----------------------------------------------
found = {}
scanned = {}
for kw in KEYWORDS:
    queries = [f'"{kw}"', kw] if len(words(kw)) > 1 else [kw]
    n = 0
    for q in queries:
        for page in range(1, PAGES + 1):
            docs = listing(q, page)
            n += len(docs)
            if not docs:
                break
            for d in docs:
                end = first(d, "final_end_date_sort")
                try:
                    end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if end_dt > NOW or end_dt < OLDEST:
                    continue
                title = first(d, "b_category_name") or first(d, "bd_category_name")
                if not title_matches(title, kw):
                    continue
                bid = str(first(d, "b_id"))
                if bid and bid not in found:
                    found[bid] = {"b_id": bid, "bid_number": first(d, "b_bid_number"), "title": title,
                                  "ministry": first(d, "ba_official_details_minName"),
                                  "department": first(d, "ba_official_details_deptName"),
                                  "closed_on": end[:10], "keyword": kw}
            last_end = first(docs[-1], "final_end_date_sort")
            if last_end and last_end[:10] < OLDEST.isoformat()[:10]:
                break  # newest first: everything further is older than the window
        if len([f for f in found.values() if f["keyword"] == kw]) >= MAX_RESULTS:
            break  # the quoted phrase was enough; skip the unquoted fallback
    scanned[kw] = n

# ---- 2. Read result pages, from cache where final ----------------------------------------
os.makedirs(CACHE_DIR, exist_ok=True)
cache = {}
if os.path.exists(CACHE):
    with open(CACHE, encoding="utf-8") as fh:
        try:
            cache = json.load(fh)
        except ValueError:
            cache = {}

cache = {b: r for b, r in cache.items() if r.get("parser") == PARSER}
MONEY = re.compile(r"[\d,]+(?:\.\d+)?")
RANK = re.compile(r"^([LH])(\d+)$", re.I)


def clean_seller(name):
    """'ACME PVT LTD (MSE,MII) ( MSE Social Category:General ) Under PMA' -> ('ACME PVT LTD', 'MSE,MII')."""
    name = re.sub(r"\s*\(\s*MSE Social Category:[^)]*\)", "", name)
    name = re.sub(r"\s+Under PMA\b", "", name).strip()
    m = re.search(r"\s*\(((?:MSE|MII|Start-?up)(?:\s*,\s*(?:MSE|MII|Start-?up))*)\)\s*$", name, re.I)
    return (name[:m.start()].strip(), m.group(1).replace(" ", "")) if m else (name, "")


def parse_result(bid):
    r = None
    for attempt in range(3):
        try:
            r = s.get(f"{BASE}/bidding/bid/getBidResultView/{bid}", timeout=60)
            r.raise_for_status()
            break
        except Exception:
            time.sleep(2 * (attempt + 1))
    if r is None or not r.ok:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    text = soup.get_text("\n", strip=True)

    def field(label):
        m = re.search(r"^" + re.escape(label) + r"\s*\n(.+)$", text, re.M)
        return m.group(1).strip() if m else ""

    sellers, prices = [], []
    for t in soup.find_all("table"):
        rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])] for tr in t.find_all("tr")]
        rows = [x for x in rows if x]
        if not rows:
            continue
        head = [h.lower() for h in rows[0]]
        if "total price" in " ".join(head):
            ip = next(i for i, h in enumerate(head) if "total price" in h)
            ir = next((i for i, h in enumerate(head) if h.startswith("rank")), -1)
            iname = 1
            for x in rows[1:]:
                if len(x) <= ip:
                    continue
                m = MONEY.search(x[ip].replace("`", ""))
                rank = (x[ir] if ir >= 0 and len(x) > ir else "").strip().upper()
                rm = RANK.match(rank)
                if not m or not rm:
                    continue  # disqualified or unranked rows are not prices
                seller, flags = clean_seller(x[iname])
                prices.append({"seller": seller, "flags": flags, "price": float(m.group(0).replace(",", "")),
                               "rank": rank, "_order": int(rm.group(2))})
        elif "seller name" in " ".join(head) and "status" in head:
            ist = head.index("status")
            for x in rows[1:]:
                if len(x) > ist:
                    sellers.append({"seller": clean_seller(x[1])[0], "status": x[ist]})
    # Rank 1 is the winner: L1 on a normal bid, H1 on a revenue bid where the highest offer wins.
    prices.sort(key=lambda p: p.pop("_order"))
    contract = next((a["href"] for a in soup.find_all("a", href=True) if "view_contracts" in a["href"]), "")
    status = field("Bid Status:")
    rec = {
        "status": status,
        "contract_duration": field("Contract Duration:"),
        "turnover_required": field("Average Turn Over of Last 3 Years:"),
        "organisation": field("Organisation:"),
        "office": field("Office:"),
        "sellers": len(sellers),
        "qualified": sum(1 for x in sellers if x["status"].lower() == "qualified"),
        "prices": prices[:5],
        "l1_seller": prices[0]["seller"] if prices else "",
        "l1_price": prices[0]["price"] if prices else None,
        "winner_rank": prices[0]["rank"] if prices else "",
        "contract_url": contract,
        "fetched_at": NOW.isoformat(timespec="seconds"),
        "parser": PARSER,
    }
    return rec


def is_final(rec, closed_on):
    if rec.get("prices") or re.search(r"cancel", rec.get("status", ""), re.I):
        return True
    try:
        return (NOW - datetime.fromisoformat(closed_on + "T00:00:00+00:00")).days > 180
    except ValueError:
        return False


ELIG_PATTERNS = {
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
    "documents_required": r"Document required\s*from seller\W{0,20}(.{5,220}?)(?=\s*\*In case|\s*Do you want|\s*Bid to RA|\s*Minimum number|\s*Number of days|$)",
}
TERM_KEYS = re.compile(r"turnover|experience|similar (work|service|project)|eligib|work order|completion certificate|"
                       r"net worth|empanel|single tender|limited tender|ISO|CMMI|consortium|local office", re.I)
BOILERPLATE = re.compile(r"seeking exemption|Traders are excluded|eligible for exemption from EMD|subject to meeting of|"
                         r"supporting documents to prove|Inspection Authority|purchase preference|resellers offering", re.I)


def english_lines(text):
    out = []
    for line in text.splitlines():
        a = "".join(ch for ch in line if 32 <= ord(ch) < 127)
        a = re.sub(r"^[^A-Za-z0-9(]+", "", a).strip()
        if re.search(r"[A-Za-z0-9]{2,}", a):
            out.append(a)
    return out


def load_bundle_reader():
    """read_bundle() from the saved document_bundle_text workflow, loaded as a library."""
    path = "/app/datasets/scripts/document_bundle_text.py"
    ns = {"__name__": "document_bundle_lib", "mcp_params": lambda default=None: {"_library": True},
          "mcp_save": lambda data: None}
    with open(path, encoding="utf-8") as fh:
        exec(compile(fh.read(), path, "exec"), ns)
    return ns["read_bundle"], ns["session"], ns["criteria_windows"]


read_bundle, bundle_session, criteria_windows = load_bundle_reader()
MAX_FILES = int(P.get("max_files", 12))


def bid_eligibility(bid):
    """Eligibility criteria from the bid document and every file it links or embeds (buyer
    terms, scope of work, specifications), read in memory. GeM keeps these after a bid closes."""
    # Bids keep a full bid document; reverse auctions only a short RA document, which
    # sometimes repeats the turnover and experience rules and sometimes does not.
    docs, source = [], ""
    for path, label in (("showbidDocument", "bid_document"), ("showradocumentPdf", "ra_document")):
        try:
            got = read_bundle(f"{BASE}/{path}/{bid}", bundle_session(), max_files=MAX_FILES)
        except Exception:
            continue
        if got and got[0]["kind"] == "pdf":
            docs, source = got, label
            break
    if not docs:
        return {"error": "no bid or RA document"}
    root_lines = english_lines(docs[0]["text"])
    # A reverse auction document links its parent bid; when that was reached, its criteria
    # count as this auction's criteria.
    parent = next((d for d in docs[1:] if "showbidDocument" in d["url"] and d["kind"] == "pdf"), None)
    flats = [" ".join(root_lines)]
    if source == "ra_document" and parent:
        flats.append(" ".join(english_lines(parent["text"])))
    fields = {}
    for k, pat in ELIG_PATTERNS.items():
        for flat in flats:
            m = re.search(pat, flat, re.I)
            if m:
                fields[k] = m.group(1).strip()
                break
    # Buyer terms: the passages that state criteria in the nested files (RFP, ATC, scope),
    # which is where buyers usually spell out turnover and similar-work rules; failing that,
    # criteria sentences from the rest of the bid document.
    passages = []
    for d in sorted(docs[1:], key=lambda d: -len(d["text"])):
        w = criteria_windows("\n".join(english_lines(d["text"])), 700)
        if w:
            passages.append(f"[{d['name']}] {w}")
        if sum(map(len, passages)) > 1400:
            break
    if not passages:
        terms = [l for l in root_lines[len(root_lines) // 3:]
                 if len(l) > 25 and TERM_KEYS.search(l) and not BOILERPLATE.search(l)]
        passages = [" ".join(dict.fromkeys(terms))]
    out = {"source": source, **fields, "buyer_terms": " ".join(passages)[:1500],
           "documents": [{"name": d["name"], "kind": d["kind"], "url": d["url"],
                          **({"note": d["error"]} if d["error"] else {})}
                         for d in docs if d["url"]][:15],
           "files_read": len(docs)}
    if source == "ra_document":
        if parent:
            out["parent_bid_document"] = parent["url"]
        else:
            out["note"] = "reverse auction document only; the parent bid may set more criteria"
    return out


todo = [b for b in found if b not in cache]
fresh = {}
with ThreadPoolExecutor(max_workers=WORKERS) as ex:
    for bid, rec in zip(todo, ex.map(parse_result, todo)):
        if rec:
            fresh[bid] = rec

final = {b: r for b, r in fresh.items() if is_final(r, found[b]["closed_on"])}

# Eligibility only for the bids that will be returned, and only once per bid.
if WITH_ELIGIBILITY:
    def rank_key(b):
        rec = cache.get(b) or fresh.get(b) or {}
        return (rec.get("l1_price") is None, [-ord(c) for c in found[b]["closed_on"]])
    shown = [b for b in sorted(found, key=rank_key)
             if (cache.get(b) or fresh.get(b)) and (not ONLY_PRICED or (cache.get(b) or fresh.get(b)).get("prices"))][:MAX_RESULTS]
    need = [b for b in shown if "eligibility" not in (cache.get(b) or fresh.get(b))
            or "error" in (cache.get(b) or fresh.get(b))["eligibility"]]
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for b, el in zip(need, ex.map(bid_eligibility, need)):
            rec = cache.get(b) or fresh.get(b)
            rec["eligibility"] = el
            if b in cache and "error" not in el:
                final[b] = rec  # a cached record gained eligibility; write it back
if final:
    with open(CACHE + ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        current = {}
        if os.path.exists(CACHE):
            with open(CACHE, encoding="utf-8") as fh:
                try:
                    current = json.load(fh)
                except ValueError:
                    current = {}
        current = {b: r for b, r in current.items() if r.get("parser") == PARSER}
        current.update(final)
        with open(CACHE + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(current, fh, ensure_ascii=False)
        os.replace(CACHE + ".tmp", CACHE)

# ---- 3. Assemble the answer --------------------------------------------------------------
results = []
for bid, meta in found.items():
    rec = cache.get(bid) or fresh.get(bid)
    if not rec:
        continue
    if ONLY_PRICED and not rec.get("prices"):
        continue
    results.append({
        "bid_number": meta["bid_number"],
        "title": meta["title"],
        "buyer": " / ".join(x for x in (rec.get("organisation"), meta["department"], meta["ministry"]) if x and x.lower() != "na"),
        "closed_on": meta["closed_on"],
        "status": rec.get("status"),
        "contract_duration": rec.get("contract_duration"),
        "sellers": rec.get("sellers"),
        "qualified": rec.get("qualified"),
        "l1_seller": rec.get("l1_seller"),
        "l1_price": rec.get("l1_price"),
        "winner_rank": rec.get("winner_rank"),
        "prices": rec.get("prices"),
        "result_url": f"{BASE}/bidding/bid/getBidResultView/{bid}",
        "contract_url": rec.get("contract_url"),
        "document_url": f"{BASE}/{'showradocumentPdf' if (rec.get('eligibility') or {}).get('source') == 'ra_document' else 'showbidDocument'}/{bid}",
        "eligibility": rec.get("eligibility"),
        "keyword": meta["keyword"],
    })
priced = [r for r in results if r["l1_price"] is not None]
priced.sort(key=lambda r: r["closed_on"], reverse=True)
unpriced = sorted((r for r in results if r["l1_price"] is None), key=lambda r: r["closed_on"], reverse=True)
results = (priced + unpriced)[:MAX_RESULTS]
# Revenue bids (H1 wins) are not purchase prices, so they stay out of the price range.
l1 = [r["l1_price"] for r in priced if str(r.get("winner_rank", "")).startswith("L")]

os.makedirs(CACHE_DIR, exist_ok=True)
last = os.path.join(CACHE_DIR, "last_search.json")
with open(last, "w", encoding="utf-8") as fh:
    json.dump({"keywords": KEYWORDS, "results": results}, fh, ensure_ascii=False)

mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": NOW.isoformat(timespec="seconds"),
    "records_written": len(results),
    "artifacts": [last, CACHE] if os.path.exists(CACHE) else [last],
    "scope": {"discovered": len(found), "processed": len(found), "failed": len([b for b in todo if b not in fresh])},
    "keywords": KEYWORDS,
    "window_years": YEARS,
    "listing_rows_scanned": scanned,
    "matched_bids": len(found),
    "result_pages_fetched": len(todo),
    "served_from_cache": len(found) - len(todo),
    "summary": {
        "priced_results": len(priced),
        "l1_min": min(l1) if l1 else None,
        "l1_median": statistics.median(l1) if l1 else None,
        "l1_max": max(l1) if l1 else None,
        "currency": "INR",
        "note": ("GeM prices are the seller's total bid value for the whole bid, including all items and the full "
                 "contract duration. l1_price is the rank-1 offer; on revenue bids (winner_rank H1) the highest "
                 "offer wins, and those are left out of the min, median and max."),
    },
    "results": results,
})
