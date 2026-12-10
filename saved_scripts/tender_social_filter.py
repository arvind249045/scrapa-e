"""Social-sector filter: find the tenders an NGO or social-service agency can bid on.

Sibling of tender_opportunity_filter (the GenAI one), same shape: read the ledgers,
score each tender title against keyword tiers, push out obvious non-matches with a
negative list, and return a scored shortlist where every row says why it matched.
It is a separate script, not a tier of the GenAI filter, because the two negative
lists contradict each other: "awareness programme", "capacity building training",
"skill development training" and "workshop" are noise for AI work and the core of
NGO work.

Tiers, strongest first:
  ngo       the tender names the bidder type: NGO, voluntary organisation, civil
            society, Section 8 company, not-for-profit, CSR implementing agency,
            empanelment of NGOs.
  social    programme delivery work: awareness, IEC and behaviour change, community
            mobilisation, counselling, helplines, running a home or centre, training
            and skilling, livelihood promotion, implementing-agency roles.
Context words (anganwadi, ICDS, SHG, Swachh Bharat, divyang, NRLM, tribal ...) are not a
tier. On their own they mostly mean a building, so they only add +15 each (max +30) to
a tender that already hit a tier.
  research  studies NGOs and social research agencies bid on: social audit, impact
            assessment, baseline and endline surveys, third-party monitoring,
            evaluation of a scheme, socio-economic and household surveys.

Params, all optional:
  tiers            default ["ngo", "social", "research"].
  min_score        default 30.
  recall           true keeps every tier hit that still scores >= 0, for an LLM downstream.
  since            ISO timestamp: only tenders first seen after it (the router's as_of).
  published_from   ISO date, e.g. "2026-09-20": keep only tenders whose own published
                   date is on or after it. Rows whose published date cannot be read are
                   kept and marked published_parsed=false, so nothing silently vanishes.
  include_closed   include tenders past their deadline. Default false.
  sources          limit to some ledgers, e.g. ["gem", "nic/mahatenders_gov_in"].
  csv_path         score one CSV instead of the ledgers.
  rows             score a list of rows posted by the caller (the router's new_rows).
  add_keywords     {"social": [...]} extra terms per tier.
  add_negatives    extra negative terms.
  limit            cap rows written. Default 5000.
  inline_limit     cap rows returned inline. Default 100.
  compact          inline rows carry only tier, score, tender_id, title, source,
                   organisation, closing and link.
  out_name         output file name under govt-tenders/opportunities. Default
                   "social_latest".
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
_name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(P.get("out_name") or "social_latest"))
MATCHES = os.path.join(OUT, _name if _name.endswith(".csv") else _name + ".csv")
TIERS = list(P.get("tiers") or ["ngo", "social", "research"])
MIN_SCORE = int(P.get("min_score", 30))
RECALL = bool(P.get("recall", False))
COMPACT = bool(P.get("compact", False))
SINCE = P.get("since")
PUBLISHED_FROM = P.get("published_from")
INCLUDE_CLOSED = bool(P.get("include_closed", False))
SOURCES = set(P.get("sources") or [])
CSV_PATH = P.get("csv_path")
ROWS = P.get("rows")
if isinstance(ROWS, str):
    import json
    ROWS = json.loads(ROWS or "[]")
LIMIT = int(P.get("limit", 5000))
INLINE_LIMIT = int(P.get("inline_limit", 100))
NOW = datetime.now(timezone.utc)
FETCHED_AT = NOW.isoformat(timespec="seconds")
IST = timezone(timedelta(hours=5, minutes=30))

TIER_ORDER = ["ngo", "social", "research"]
WEIGHTS = {"ngo": 100, "social": 80, "research": 60}
NEGATIVE_WEIGHT = -60  # one civil or supply hit sinks a single social match (80 - 60 < 30)

KEYWORDS = {
    "ngo": [
        "ngo", "ngos", "non governmental organisation", "non governmental organization",
        "non government organisation", "non government organization",
        "voluntary organisation", "voluntary organization", "voluntary organisations",
        "voluntary agency", "voluntary agencies", "civil society organisation",
        "civil society organization", "community based organisation",
        "community based organization", "section 8 company", "section 25 company",
        "not for profit", "non profit", "nonprofit", "charitable trust", "charitable society",
        "registered society", "social organisation", "social organization",
        "social service organisation", "social service organization",
        "csr implementing agency", "csr implementation agency", "implementing ngo",
        "partner ngo", "nodal ngo", "empanelment of ngo", "empanelment of ngos",
        "selection of ngo", "selection of ngos",
    ],
    # Delivery WORK only. The places and schemes it happens in are CONTEXT below.
    "social": [
        # Collectives and livelihoods, as work
        "livelihood", "livelihoods", "livelihood promotion", "community mobilisation",
        "community mobilization", "community mobiliser", "community resource person",
        "social mobilisation", "social mobilization", "formation of shg",
        "formation of shgs", "shg formation", "producer group formation",
        # Protection and care services
        "child protection", "childline", "counselling", "counseling", "helpline",
        "de addiction", "deaddiction", "nasha mukt", "legal aid", "targeted intervention",
        "harm reduction", "gender",
        "running of", "operation of", "operationalisation of", "operationalization of",
        "management of",
        # Behaviour change and outreach
        "iec", "information education and communication", "behaviour change",
        "behavior change", "bcc", "sbcc", "awareness campaign", "awareness generation",
        "awareness programme", "awareness program", "awareness activities",
        "awareness activity", "public awareness", "community awareness", "sensitisation",
        "sensitization", "nukkad natak", "street play", "jan andolan",
        "outreach programme", "outreach program", "health camp", "health camps",
        # Education and skilling
        "adult education", "adult literacy", "literacy programme", "literacy program",
        "bridge course", "out of school children", "remedial education",
        "skill development", "skill training", "capacity building", "training of shg",
        "training of shgs", "training of women", "vocational training",
        "placement linked", "entrepreneurship development",
        # Delivery roles
        "implementation agency", "implementing agency", "project implementing agency",
        "technical support agency", "resource agency", "support organisation",
        "support organization",
    ],
    "research": [
        "social audit", "impact assessment", "impact evaluation", "evaluation study",
        "evaluation of scheme", "evaluation of the scheme", "concurrent evaluation",
        "third party monitoring", "third party evaluation", "third party assessment",
        "baseline survey", "baseline study", "endline survey", "endline study",
        "midline survey", "household survey", "socio economic survey",
        "socio economic study", "social survey", "beneficiary survey",
        "beneficiary satisfaction", "need assessment", "needs assessment",
        "situational analysis", "process documentation", "monitoring and evaluation",
        "social impact assessment", "gender audit", "research study", "evaluation",
    ],
}

# Where social work happens, not the work itself. Alone these mostly mean a building
# ("Anganwadi Kendra Bhavan Nirman", "repair of ICDS compound wall"), so they are not a
# tier: they add CONTEXT_BONUS each, up to CONTEXT_MAX, to a tender that hit a tier.
CONTEXT = [
    "self help group", "self help groups", "shg", "shgs", "nrlm", "srlm", "day nrlm",
    "day nulm", "nulm", "anganwadi", "icds", "poshan", "nutrition", "malnutrition",
    "women and child", "women empowerment", "women welfare", "mission shakti",
    "mission vatsalya", "beti bachao", "sakhi", "one stop centre", "one stop center",
    "old age home", "senior citizen", "senior citizens", "elderly", "divyang", "divyangjan",
    "persons with disabilities", "persons with disability", "differently abled",
    "disability", "shelter home", "night shelter", "homeless", "destitute", "orphan",
    "juvenile", "observation home", "swadhar", "ujjawala", "ujjwala", "trafficking",
    "child labour", "bonded labour", "tribal", "scheduled caste", "minority", "migrant",
    "transgender", "manual scavenger", "social welfare", "social justice", "welfare scheme",
    "swachh bharat", "odf plus", "community health", "asha", "hiv", "tb mukt",
    "mid day meal", "pm poshan", "ddu gky", "pmkvy", "rseti", "adolescent girls",
    "menstrual hygiene", "creche", "early childhood", "migration support",
]
CONTEXT_BONUS, CONTEXT_MAX = 15, 30

NEGATIVES = [
    # Civil and engineering works
    "civil work", "civil works", "construction of", "construction work", "road work",
    "repair of", "repairing of", "renovation", "reconstruction", "strengthening of",
    "widening", "bridge", "culvert", "drain", "drainage", "sewerage", "boundary wall",
    "plumbing", "electrification", "electrical work", "street light", "pipeline",
    "pipe line", "borewell", "earth work", "desilting", "painting work", "flooring",
    "roofing", "toilet block construction", "building work", "maintenance work",
    # Goods and equipment
    "supply of", "supply and installation", "supply installation", "procurement of",
    "purchase of", "rate contract", "spare parts", "equipment", "machinery",
    "furniture", "stationery", "computer", "laptop", "printer", "server", "software",
    "licence", "license", "subscription", "medicine", "drugs", "surgical", "reagent",
    "chemical", "consumable", "kit", "kits", "vehicle", "vehicles", "tyre", "battery",
    "transformer", "cable", "solar", "air conditioner", "cctv",
    # Facility and manpower services
    "hiring of", "hire of", "housekeeping", "security guard", "security services",
    "manpower supply", "outsourcing of manpower", "catering", "canteen", "laundry",
    "annual maintenance", "amc", "pest control", "printing of", "printing and supply",
    # Works vocabulary that slipped through on the first real run
    "const", "repair", "repairs", "repairing", "maintenance of", "repair and maintenance",
    "maintenance and repair", "maintenance works", "dismantling", "demolition", "rewiring",
    "renewal of", "paver", "interlocking", "cc road", "compound wall", "toilet",
    "drinking water", "dpr", "design consultancy", "door to door", "waste collection",
    "legacy waste", "composting", "waste processing", "disposal", "transportation of",
    "painting", "printing", "fabrication", "lighting", "fixing", "installation",
    "improvement work", "improvement works", "balance work", "development work",
    "estimate for", "road from", "road to", "road with", "road in", "road at",
    "road maintenance", "carbon credit", "wall painting", "beautification",
    "environmental impact assessment", "environment impact assessment", "eia",
    "manpower outsourcing", "machine", "table", "chair", "sofa", "cabinet", "curtain",
    "curtains", "market study", "iot", "hosting", "portal", "it based", "erp",
    # Hindi works vocabulary on UP, MP and Rajasthan portals
    "nirman", "bhavan", "marammat", "nali",
]
for tier, extra in (P.get("add_keywords") or {}).items():
    KEYWORDS.setdefault(tier, []).extend(extra)
    if tier not in TIER_ORDER:
        TIER_ORDER.append(tier)
        WEIGHTS.setdefault(tier, 60)
NEGATIVES.extend(P.get("add_negatives") or [])


def compile_terms(terms):
    out = []
    for t in terms:
        body = r"[\s\-_/]+".join(re.escape(part) for part in t.split())
        out.append((t, re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")))
    return out


# Short tokens that mean other things elsewhere. They count only with a supporting word.
GATED = {
    "iec": ["campaign", "activit", "awareness", "material", "communication", "outreach",
            "publicity", "behaviour", "behavior", "programme", "program"],
    "asha": ["worker", "training", "health", "village", "incentive", "sahyogini"],
    "hiv": ["awareness", "intervention", "prevention", "counsel", "community", "care", "support"],
    "gender": ["equality", "budget", "sensitis", "sensitiz", "based violence", "audit",
               "responsive", "equity", "mainstream", "women"],
    "disability": ["persons", "rehabilitation", "welfare", "inclusive", "divyang", "camp",
                   "survey", "assessment", "centre", "center", "children"],
    "nutrition": ["child", "women", "anganwadi", "mission", "poshan", "counsel",
                  "awareness", "programme", "program", "mothers", "adolescent"],
    "helpline": ["women", "child", "senior", "elder", "citizen", "counsel", "distress",
                 "mental", "kisan"],
    "counselling": ["family", "career", "psycho", "mental", "student", "women", "child",
                    "de addiction", "hiv", "trauma", "centre", "center"],
    "counseling": ["family", "career", "psycho", "mental", "student", "women", "child",
                   "de addiction", "hiv", "trauma", "centre", "center"],
    "capacity building": ["shg", "women", "community", "panchayat", "pri", "stakeholder",
                          "frontline", "anganwadi", "volunteer", "youth", "farmer"],
    "skill development": ["women", "youth", "tribal", "scheme", "rural", "minority",
                          "shg", "placement", "divyang", "ddu", "pmkvy", "livelihood"],
    "livelihood": ["mission", "rural", "urban", "women", "tribal", "shg", "promotion",
                   "support", "enhancement", "project", "programme", "program"],
    "livelihoods": ["mission", "rural", "urban", "women", "tribal", "shg", "promotion",
                    "support", "enhancement", "project", "programme", "program"],
    "research study": ["social", "impact", "scheme", "community", "women", "child",
                       "welfare", "beneficiar", "livelihood", "health", "education"],
}
# Running a facility, or being an implementing agency, is social work only when the
# title also names a social setting. Without this, "operation of anti smog gun",
# "running of cafeteria" and "implementing agency for BharatNet" all qualified.
SOCIAL_SETTING = CONTEXT + ["skill", "training", "livelihood", "awareness", "community",
                            "welfare", "women", "youth", "rural", "social", "csr",
                            "de addiction", "nasha mukt", "helpline", "counselling"]
for _t in ("running of", "operation of", "operationalisation of", "operationalization of",
           "management of", "implementation agency", "implementing agency",
           "project implementing agency", "technical support agency", "resource agency"):
    GATED[_t] = SOCIAL_SETTING
# Generic GeM training catalogue items ("Vocational Training Services - on-the-job
# training", "Soft Skill Training for Students") need a target group to be social work.
TARGET_GROUP = ["youth", "women", "rural", "tribal", "unemployed", "placement", "scheme",
                "csr", "shg", "livelihood", "divyang", "minority", "migrant", "beneficiar",
                "community", "self employment", "entrepreneur"]
for _t in ("skill training", "vocational training"):
    GATED[_t] = TARGET_GROUP
GATED["evaluation"] = ["scheme", "programme", "program", "mission", "effectiveness",
                       "outcome", "impact", "project", "centres", "centers", "study"]
GATE_PATTERNS = {term: compile_terms(co) for term, co in GATED.items()}
# In government titles NGO is also a Non-Gazetted Officer: "NGO Transit Facility",
# "officers mess and NGOs transit facility", "Ball Point pen for N G O".
_NGO_OFFICER = ["transit", "mess", "officer", "officers", "gazetted", "quarter", "quarters",
                "hostel", "residential", "accommodation", "staff", "pen", "envelope",
                "facility", "drdo", "qtrs", "qtr", "constable", "police"]
EXCLUDE_PATTERNS = {"ngo": compile_terms(_NGO_OFFICER), "ngos": compile_terms(_NGO_OFFICER)}
CONTEXT_PATTERNS = compile_terms(CONTEXT)
# Kerala titles come letter-spaced: "S t r e n g t h e n i n g", "K O L L E N G O D E".
LETTER_SPACED = re.compile(r"(?<![A-Za-z])(?:[A-Za-z] ){2,}[A-Za-z](?![A-Za-z])")


def unspace(text):
    return LETTER_SPACED.sub(lambda m: m.group(0).replace(" ", ""), text or "")


PATTERNS = {tier: compile_terms(terms) for tier, terms in KEYWORDS.items()}
PATTERNS_BY_TERM = {term: pat for tier in PATTERNS for term, pat in PATTERNS[tier]}
NEG_PATTERNS = compile_terms(NEGATIVES)
# "IEC 60947" is an electrical standard, not an outreach campaign.
IEC_STANDARD = re.compile(r"(?<![a-z0-9])iec[\s:\-]*\d")

DATE_FORMATS = ("%d-%b-%Y %I:%M %p", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%d %b, %Y", "%d %B, %Y", "%d-%b-%Y", "%d-%m-%Y",
                "%d/%m/%Y", "%Y-%m-%d", "%d.%m.%Y")


def ts(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_date(value):
    """One format per engine; the page listener hands over free text, so look inside it."""
    value = re.sub(r"\s+", " ", (value or "").strip())
    if not value:
        return None
    for fmt in DATE_FORMATS:
        try:
            t = datetime.strptime(value, fmt)
            return t if t.tzinfo else t.replace(tzinfo=timezone.utc if fmt.endswith("Z") else IST)
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", value)
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)), tzinfo=IST)
        except ValueError:
            pass
    m = re.search(r"\b(\d{1,2})[\s-]([A-Za-z]{3})[a-z]*[\s,-]+(\d{4})\b", value)
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%d %b %Y").replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def gate_ok(term, text):
    co = GATE_PATTERNS.get(term)
    if term == "iec" and IEC_STANDARD.search(text):
        return False
    if any(pat.search(text) for _, pat in EXCLUDE_PATTERNS.get(term, [])):
        return False
    return True if co is None else any(pat.search(text) for _, pat in co)


def evidence(text, term):
    pat = PATTERNS_BY_TERM.get(term)
    m = pat.search(text) if pat else None
    if not m:
        return ""
    lo, hi = max(0, m.start() - 40), min(len(text), m.end() + 40)
    return ("..." if lo else "") + text[lo:hi].strip() + ("..." if hi < len(text) else "")


def score(text):
    text = re.sub(r"\s+", " ", unspace(text).lower())
    hits, best, total, first = [], None, 0, ""
    for tier in TIER_ORDER:
        found = [term for term, pat in PATTERNS.get(tier, []) if pat.search(text) and gate_ok(term, text)]
        if found:
            first = first or evidence(text, found[0])
            best = best or tier
            total += WEIGHTS[tier] + 5 * (len(found) - 1)
            hits.extend(f"{tier}:{t}" for t in found)
    if best:
        ctx = [term for term, pat in CONTEXT_PATTERNS if pat.search(text) and gate_ok(term, text)]
        if ctx:
            total += min(CONTEXT_BONUS * len(ctx), CONTEXT_MAX)
            hits.extend(f"ctx:{t}" for t in ctx)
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
    title = row.get("title") or row.get("items") or ""
    org = " ".join(x for x in (row.get("organisation"), row.get("organisation_chain"),
                               row.get("ministry"), row.get("department")) if x)
    return {
        "lead_key": row.get("lead_key", ""),
        "source": row.get("source") or row.get("site") or row.get("portal") or source,
        "tender_id": row.get("tender_id") or row.get("bid_number") or row.get("nit") or "",
        "ref_no": row.get("ref_no", ""),
        "title": title,
        "organisation": org,
        "published": row.get("published") or row.get("start_date") or row.get("dates") or "",
        "closing": row.get("closing") or row.get("end_date") or row.get("last_date") or "",
        "link": row.get("url") or row.get("link") or "",
        "status": row.get("status", ""),
        "first_seen": row.get("first_seen", ""),
        "last_seen": row.get("last_seen", ""),
        "ledger": source,
    }


GEM_CATEGORY_PREFIX = re.compile(
    r"^\s*(?:[a-z][a-z &/,'-]{0,60}?)\s+as a service\s*[-;:]\s*"
    # "Survey or Market Research Services/ Program evaluation or assessment survey
    # services/Feedback Survey - <the real requirement>": the label says evaluation on
    # every GeM survey bid, including container surveys and petroleum market studies.
    r"|^\s*survey or market research services/.*?feedback survey\s*-\s*", re.I)


def scorable_title(row):
    title = row.get("title") or ""
    stripped = GEM_CATEGORY_PREFIX.sub("", title)
    return stripped if stripped.strip() else title


FIELDS = ["tier", "score", "matched", "evidence", "lead_key", "source", "tender_id", "ref_no", "title",
          "organisation", "published", "published_parsed", "closing", "link", "status", "first_seen",
          "last_seen", "ledger"]


def iter_rows():
    if ROWS is not None:
        for raw in ROWS:
            if isinstance(raw, dict):
                yield raw.get("ledger") or raw.get("engine") or "rows", raw
        return
    for path in ledger_files():
        source = "csv" if CSV_PATH else path.replace(GT + "/", "").replace("/state/ledger.csv", "").strip("/")
        try:
            fh = open(path, encoding="utf-8-sig", newline="")
        except FileNotFoundError:
            continue
        with fh:
            for raw in csv.DictReader(fh):
                yield source, raw


since_t = ts(SINCE)
pub_from = parse_date(PUBLISHED_FROM) if PUBLISHED_FROM else None
scanned = dropped_negative = dropped_published = 0
unparsed_kept = 0
per_source, rows_out = {}, []
for source, raw in iter_rows():
    scanned += 1
    row = normalise(raw, source)
    if since_t and (ts(row["first_seen"]) or NOW) <= since_t:
        continue
    if not INCLUDE_CLOSED:
        if row["status"] in ("closed", "withdrawn", "removed"):
            continue
        close = parse_date(row["closing"])
        if close and close < NOW:
            continue
    tier, total, hits, why = score(scorable_title(row))
    if not tier or tier not in TIERS:
        continue
    if total < (0 if RECALL else MIN_SCORE):
        dropped_negative += 1
        continue
    published = parse_date(row["published"])
    row["published_parsed"] = bool(published)
    if pub_from:
        if published and published < pub_from:
            dropped_published += 1
            continue
        if not published:
            unparsed_kept += 1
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
compact_keys = ("tier", "score", "tender_id", "title", "source", "organisation", "closing", "link")
mcp_save({
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": FETCHED_AT,
    "records_written": len(rows_out),
    "artifacts": [MATCHES],
    "scope": {"discovered": scanned, "processed": scanned, "failed": 0},
    "as_of": FETCHED_AT,
    "since": SINCE,
    "published_from": PUBLISHED_FROM,
    "scanned": scanned,
    "matched": matched,
    "returned": len(rows_out),
    "by_tier": by_tier,
    "by_source": dict(sorted(per_source.items(), key=lambda kv: -kv[1])[:25]),
    "tiers": TIERS,
    "min_score": MIN_SCORE,
    "recall": RECALL,
    "dropped_negative": dropped_negative,
    "dropped_published_before": dropped_published,
    "kept_without_published_date": unparsed_kept,
    "rows_mode": ROWS is not None,
    "new_rows": ([{k: r[k] for k in compact_keys} for r in rows_out[:INLINE_LIMIT]] if COMPACT
                 else rows_out[:INLINE_LIMIT]),
    "download": [MATCHES.replace("/app/datasets/", "/files/")],
})
