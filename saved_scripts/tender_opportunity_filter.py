"""Opportunity filter: skim every tender ledger for the tenders that match your keyword tiers.

Layer two on top of the listeners. The ledgers hold everything scraped; this reads them
and returns only the tenders whose text matches the keyword tiers you define, scored and
tiered, so a person or an LLM only ever looks at a shortlist.

The tiers below are a worked EXAMPLE; replace the KEYWORDS and WEIGHTS with whatever you
are bidding on. Tiers, strongest first:
  genai     generative AI, LLMs, RAG, agents, chatbots, voice bots and assistants.
            No vendor or brand names, so licence and subscription purchases stay out.
  ai_ml     optional classic AI and ML: prediction, vision, OCR, speech, analytics.
            Opt in with tiers=["genai","ai_ml"].
A broad software/SI/ERP/portal tier was removed because it produced only noise
(8 of 8 junk on a measured 4,882-lead batch). A tender matching only civil, supply
or manpower vocabulary is pushed out by the negative list, which is how
"supply of transformer" stops looking like AI.

Params, all optional:
  tiers            which tiers to return. Default ["genai"]. Pass
                   ["genai","ai_ml"] to include classic AI and ML too.
  min_score        drop weak matches. Default 30.
  since            an ISO timestamp: only tenders first seen after it, so a cron filters
                   just the new ones. Use the router's `as_of`.
  include_closed   include tenders past their deadline. Default false.
  sources          limit to some ledgers, e.g. ["gem", "nic/mahatenders_gov_in"].
  csv_path         read one CSV instead of the ledgers (a router snapshot works).
  rows             a list of tender rows to score instead of reading anything from disk,
                   e.g. the router's new_rows as n8n hands them over. Router lead rows
                   and raw ledger rows both work.
  add_keywords     {"genai": [...], "ai_ml": [...]} extra terms.
  add_negatives    extra terms for the negative list.
  limit            cap the rows returned. Default 5000.
  recall           true keeps every tender that hit a requested tier and still scores
                   >= 0, so a downstream LLM decides. Layer one should be generous,
                   but negative-scoring rows (civil work that merely brushed a
                   keyword) are dropped rather than burning LLM tokens.
  compact          true returns only tier, score, tender_id, title, source, closing and
                   link in new_rows, so one n8n item stays small enough for an LLM call.
  out_name         output filename, default "matches_latest". Give each scheduled call
                   its own name (e.g. "genai_only") so two callers never overwrite each
                   other's CSV.

Output: matches_latest.csv under govt-tenders/opportunities plus the rows inline, each
carrying tier, score, the terms that matched and the text around the first hit, so a
filter decision is always explainable and the keyword list can be tuned from evidence.
"""
import csv
import glob
import os
import re
from datetime import datetime, timedelta, timezone

P = mcp_params({})
ROOT = "/app/datasets"
GT = os.path.join(ROOT, "govt-tenders")
OUT = P.get("out_dir", os.path.join(GT, "opportunities"))
os.makedirs(OUT, exist_ok=True)
_name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(P.get("out_name") or "matches_latest"))
MATCHES = os.path.join(OUT, _name if _name.endswith(".csv") else _name + ".csv")
TIERS = list(P.get("tiers") or ["genai"])
MIN_SCORE = int(P.get("min_score", 30))
RECALL = bool(P.get("recall", False))
COMPACT = bool(P.get("compact", False))
SINCE = P.get("since")
INCLUDE_CLOSED = bool(P.get("include_closed", False))
SOURCES = set(P.get("sources") or [])
CSV_PATH = P.get("csv_path")
ROWS = P.get("rows")
if isinstance(ROWS, str):  # some callers send the array as a JSON string
    import json
    ROWS = json.loads(ROWS or "[]")
LIMIT = int(P.get("limit", 5000))
INLINE_LIMIT = int(P.get("inline_limit", 100))
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
IST = timezone(timedelta(hours=5, minutes=30))

# A genai hit alone clears any threshold; classic ai_ml is opt-in and weaker.
# There is no broad software tier any more.
WEIGHTS = {"genai": 100, "ai_ml": 60}
NEGATIVE_WEIGHT = -45

KEYWORDS = {
    "genai": [
        # Models. No vendor or brand names (chatgpt, openai, claude, gemini, copilot):
        # those match licence and subscription buying, not build work.
        "generative ai", "generative artificial intelligence", "gen ai", "genai",
        "llm", "llms", "large language model", "small language model",
        "foundation model", "frontier model", "multimodal model", "transformer model",
        "model fine tuning", "llm fine tuning", "fine tuning of model",
        "prompt engineering", "on premise llm", "self hosted model", "sovereign ai",
        # Retrieval
        "retrieval augmented", "rag based", "rag pipeline", "rag solution",
        "vector database", "vector search", "vector store", "embedding model",
        "semantic search", "knowledge assistant", "knowledge base bot",
        "knowledge retrieval",
        # Agents
        "agentic", "agentic ai", "ai agent", "ai agents", "autonomous agent",
        "multi agent", "agent orchestration", "workflow agent",
        # Conversational surfaces: these are the product, so they belong here and
        # not in ai_ml, where they used to lose to the classic-AI weighting.
        "chatbot", "chat bot", "chatbot development", "ai chatbot",
        "ai based chatbot", "ai enabled chatbot", "ai powered chatbot",
        "conversational ai", "conversational bot", "conversational interface",
        "voice bot", "voicebot", "ai ivr", "intelligent ivr", "voice assistant",
        "virtual assistant", "digital assistant", "ai assistant",
        "intelligent assistant", "whatsapp bot", "whatsapp chatbot", "faq bot",
        "helpdesk bot", "grievance chatbot", "citizen assistant",
        "query resolution bot", "self service bot",
        # Documents and generation. Never bare "fine tuning" (matched an audio
        # equipment tender) or bare "content generation" (matched a light and
        # sound show); both stay scoped.
        "document intelligence", "intelligent document",
        "intelligent document processing", "document summarization",
        "document summarisation", "text summarization", "text summarisation",
        "ai content generation", "generative content", "drafting assistant",
        "machine translation", "translation engine",
        # Natural language querying
        "natural language query", "natural language interface",
        "natural language search", "natural language understanding",
        "text to sql", "nl2sql",
        # Speech and Indic language
        "speech to text", "text to speech", "automatic speech recognition",
        "voice ai", "speech ai", "real time translation", "multilingual ai",
        "indic language", "bhashini", "vernacular ai",
        # Directional AI-build phrasing
        "ai based solution", "ai powered platform", "ai enabled platform",
        "ai driven platform", "ai solution development", "ai use case",
        "ai proof of concept", "ai poc", "ai integration", "ai implementation",
    ],
    "ai_ml": [
        "artificial intelligence", "machine learning", "deep learning", "neural network",
        "natural language", "nlp", "computer vision", "video analytics", "image analytics",
        "facial recognition", "face recognition", "number plate recognition", "anpr",
        "predictive analytics", "predictive maintenance", "recommendation engine",
        "speech recognition", "ocr", "data science",
        "big data", "data lake", "business intelligence", "decision support system",
    ],
}
NEGATIVES = [
    "civil work", "construction of", "road work", "repair of road", "bridge", "culvert",
    "drainage", "sewerage", "boundary wall", "plumbing", "sanitary", "furniture",
    "stationery", "uniform", "tree plantation", "horticulture", "catering", "housekeeping",
    "security guard", "manpower supply", "vehicle hire", "hiring of vehicle", "ambulance",
    "medicine", "surgical", "pipe line", "pipeline laying", "borewell", "electrification",
    "transformer", "street light", "solar panel", "air conditioner", "printing and supply",
    "shelmac", "pot holes", "painting work", "earth work", "desilting",
    "reconstruction", "renovation", "strengthening of", "widening", "event management",
    "seminar", "workshop management", "exhibition",
    # Licence, subscription and hardware traps: someone is buying seats or boxes,
    # not commissioning a build.
    "subscription", "subscriptions", "renewal of licence", "renewal of license",
    "licence renewal", "license renewal", "software licence", "software license",
    "supply of licence", "supply of license", "user licence", "user license",
    "perpetual licence", "perpetual license", "annual technical support",
    "amc of software", "microsoft 365", "office 365", "google workspace", "adobe",
    "autocad", "antivirus", "supply and installation of computer",
    "supply of laptop", "supply of desktop", "supply of server", "supply of gpu",
    "gpu server", "gpu workstation", "hardware procurement", "cloud credits",
    "data centre space", "bandwidth", "leased line",
    # Training and awareness rather than a build
    "training programme on", "certification course", "capacity building training",
    "awareness programme", "skill development training", "internship",
    "text book", "textbook", "books", "reagent", "chemical", "consumable", "lab equipment",
    "laboratory equipment", "glassware", "blood", "diagnostic kit", "spare parts",
]
for tier, extra in (P.get("add_keywords") or {}).items():
    KEYWORDS.setdefault(tier, []).extend(extra)
NEGATIVES.extend(P.get("add_negatives") or [])


def compile_terms(terms):
    """Word-boundary patterns, so `rag` never fires inside `storage` and spacing varies.

    Python 3.7+ re.escape() no longer escapes spaces, so the old
    replace-escaped-space trick never matched anything and multi-word terms only
    ever matched one literal space: "chat-bot" and "chat  bot" silently missed.
    Split on whitespace and rejoin with a separator class instead.
    """
    out = []
    for t in terms:
        body = r"[\s\-_/]+".join(re.escape(part) for part in t.split())
        out.append((t, re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")))
    return out


# Short tokens that are words in other worlds: "llm" is also a law degree, "claude" a
# name, "erp"/"crm" appear in part numbers. They only count when an AI or software word
# keeps them company.
GATED = {
    "llm": ["ai", "model", "language", "genai", "generative", "chatbot", "machine learning"],
    "llms": ["ai", "model", "language", "generative"],
    "nlp": ["ai", "language", "text", "machine learning"],
    "ocr": ["document", "scan", "digiti", "text", "software", "data entry"],
    "speech to text": ["software", "ai", "engine", "api", "solution", "platform", "transcription"],
    "text to speech": ["software", "ai", "engine", "api", "solution", "platform"],
}
GATE_PATTERNS = {term: compile_terms(co) for term, co in GATED.items()}
PATTERNS = {tier: compile_terms(terms) for tier, terms in KEYWORDS.items()}

# Tenders say "with AI Capabilities" as often as "AI-powered", and a bare token
# list cannot catch that. Bare \bAI\b alone is 50% precision on real data: it also
# grabs "parks at AI Block", a Kolkata address. Requiring a solution word next to
# it measured 100% precision on a 4,882-lead batch.
AI_GUARDED = re.compile(
    r"(?<![a-z0-9])ai(?![a-z0-9])[\s\-,]{0,3}"
    r"(?:capabilit|solution|based|enabled|powered|driven|tool|platform|module|"
    r"feature|model|engine|system|integrat|assistant|agent|chatbot|bot|analytic|"
    r"readiness|stack|infra|compute)"
    r"|(?:with|using|leverag\w*|powered\s+by|enabled\s+by)\s+ai(?![a-z0-9])", re.I)
NEG_PATTERNS = compile_terms(NEGATIVES)
PATTERNS_BY_TERM = {term: pat for tier in PATTERNS for term, pat in PATTERNS[tier]}
DATE_FORMATS = ("%d-%b-%Y %I:%M %p", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S",
                "%d %b, %Y", "%d %B, %Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d")


def ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def closing_time(value):
    """Deadlines come in one format per engine; DoIT&C's is `16 Jul, 2026`."""
    value = (value or "").strip()
    for fmt in DATE_FORMATS:
        try:
            t = datetime.strptime(value, fmt)
            return t.replace(tzinfo=timezone.utc if fmt.endswith("Z") else IST)
        except ValueError:
            pass
    return None


def gate_ok(term, text):
    """True when an ambiguous token has a co-term nearby, or is not ambiguous at all."""
    co = GATE_PATTERNS.get(term)
    return True if co is None else any(pat.search(text) for _, pat in co)


def evidence(text, term):
    pat = PATTERNS_BY_TERM.get(term) or (AI_GUARDED if term == "ai (guarded)" else None)
    if pat is None:
        return ""
    m = pat.search(text)
    if not m:
        return ""
    lo, hi = max(0, m.start() - 40), min(len(text), m.end() + 40)
    return ("..." if lo else "") + text[lo:hi].strip() + ("..." if hi < len(text) else "")


def score(text):
    """Returns (tier, score, matched terms, evidence): the tier is the strongest hit."""
    text = re.sub(r"\s+", " ", (text or "").lower())
    hits, best, total, first = [], None, 0, ""
    for tier in ("genai", "ai_ml"):
        found = [term for term, pat in PATTERNS[tier] if pat.search(text) and gate_ok(term, text)]
        if tier == "genai" and not found and AI_GUARDED.search(text):
            found = ["ai (guarded)"]
        if found:
            first = first or evidence(text, found[0])
            best = best or tier
            total += WEIGHTS[tier] + 5 * (len(found) - 1)
            hits.extend(f"{tier}:{t}" for t in found)
    negatives = [term for term, pat in NEG_PATTERNS if pat.search(text)]
    if negatives:
        total += NEGATIVE_WEIGHT * len(negatives)
        hits.extend(f"neg:{t}" for t in negatives)
    return best, total, hits, first


def ledger_files():
    if CSV_PATH:
        return [CSV_PATH]
    paths = sorted(glob.glob(os.path.join(GT, "*", "state", "ledger.csv"))
                   + glob.glob(os.path.join(GT, "*", "*", "state", "ledger.csv")))
    if SOURCES:
        paths = [p for p in paths if any(("/" + s + "/") in p.replace(GT, "") for s in SOURCES)]
    return paths


def normalise(row, source):
    """Ledgers differ per engine; this is the one shape the filter scores."""
    title = row.get("title") or row.get("items") or ""
    org = " ".join(x for x in (row.get("organisation"), row.get("organisation_chain"),
                               row.get("ministry"), row.get("department")) if x)
    return {
        "lead_key": row.get("lead_key", ""),
        "source": row.get("source") or row.get("site") or source,
        "tender_id": row.get("tender_id") or row.get("bid_number") or row.get("nit") or "",
        "ref_no": row.get("ref_no", ""),
        "title": title,
        "organisation": org,
        "published": row.get("published") or row.get("start_date") or "",
        "closing": row.get("closing") or row.get("end_date") or row.get("last_date") or "",
        "link": row.get("url") or row.get("link") or "",
        "status": row.get("status", ""),
        "first_seen": row.get("first_seen", ""),
        "last_seen": row.get("last_seen", ""),
        "ledger": source,
    }


# GeM rows carry no title; `items` is used instead, and it is prefixed with GeM's
# own category label, e.g. "Artificial intelligence, Machine Learning, and Deep
# Learning as a Service - Development, O&M; Chatbots/Conversational Agents, ...".
# That taxonomy label made ~44 GeM bids score ai_ml on the prefix before the real
# requirement in the tail was ever read. Score the tail; keep the full string for
# display. Same principle as not scoring the issuing department's name.
GEM_CATEGORY_PREFIX = re.compile(
    r"^\s*(?:artificial intelligence|machine learning|deep learning|[a-z][a-z &/,'-]{0,60}?)"
    r"\s+as a service\s*[-;:]\s*", re.I)


def scorable_title(row):
    title = row.get("title") or ""
    stripped = GEM_CATEGORY_PREFIX.sub("", title)
    return stripped if stripped.strip() else title


FIELDS = ["tier", "score", "matched", "evidence", "lead_key", "source", "tender_id", "ref_no", "title",
          "organisation", "published", "closing", "link", "status", "first_seen", "last_seen", "ledger"]


def iter_rows():
    """(source, raw row) pairs, from the rows param or from the ledger files."""
    if ROWS is not None:
        for raw in ROWS:
            if isinstance(raw, dict):
                yield raw.get("ledger") or raw.get("engine") or "rows", raw
        return
    for path in ledger_files():
        source = "csv" if CSV_PATH else path.replace(GT + os.sep, "").replace(GT + "/", "").replace(
            os.path.join("state", "ledger.csv"), "").replace("/state/ledger.csv", "").strip("/\\")
        try:
            fh = open(path, encoding="utf-8-sig", newline="")
        except FileNotFoundError:
            continue
        with fh:
            for raw in csv.DictReader(fh):
                yield source, raw


since_t = ts(SINCE)
scanned = 0
dropped_negative = 0
per_source, rows_out = {}, []
for source, raw in iter_rows():
    scanned += 1
    row = normalise(raw, source)
    if since_t and (ts(row["first_seen"]) or NOW) <= since_t:
        continue
    if not INCLUDE_CLOSED:
        if row["status"] in ("closed", "withdrawn", "removed"):
            continue
        close = closing_time(row["closing"])
        if close and close < NOW:
            continue
    # The title is the tender; the issuing department's name is not, or every
    # tender from a "Department of e-Governance" would look like a software job.
    tier, total, hits, why = score(scorable_title(row))
    if not tier or tier not in TIERS:
        continue
    # Recall mode is generous, not blind: a row that only brushed a keyword and
    # then collected negatives (civil work, licence buying) is noise, and shipping
    # it downstream just spends LLM tokens to reach the same conclusion.
    if total < (0 if RECALL else MIN_SCORE):
        dropped_negative += 1
        continue
    key = row["source"] if (CSV_PATH or ROWS is not None) else row["ledger"]
    per_source[key] = per_source.get(key, 0) + 1
    rows_out.append({**row, "tier": tier, "score": total,
                     "matched": "; ".join(hits[:8]), "evidence": why[:160]})

matched = len(rows_out)
rows_out.sort(key=lambda r: (-r["score"], r["closing"] or "zzz"))
rows_out = rows_out[:LIMIT]
with open(MATCHES, "w", newline="", encoding="utf-8-sig") as fh:
    w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows_out)

by_tier = {}
for r in rows_out:
    by_tier[r["tier"]] = by_tier.get(r["tier"], 0) + 1
mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(rows_out),
    "artifacts": [MATCHES],
    "scope": {"discovered": scanned, "processed": scanned, "failed": 0},
    "as_of": FETCHED_AT,
    "since": SINCE,
    "scanned": scanned,
    "matched": matched,
    "returned": len(rows_out),
    "by_tier": by_tier,
    "by_source": dict(sorted(per_source.items(), key=lambda kv: -kv[1])[:25]),
    "tiers": TIERS,
    "min_score": MIN_SCORE,
    "recall": RECALL,
    "dropped_negative": dropped_negative,
    "rows_mode": ROWS is not None,
    "new_rows": ([{k: r[k] for k in ("tier", "score", "lead_key", "tender_id", "title", "source", "closing", "link")}
                  for r in rows_out[:INLINE_LIMIT]] if COMPACT else rows_out[:INLINE_LIMIT]),
    "download": [MATCHES.replace("/app/datasets/", "/files/")],
})
