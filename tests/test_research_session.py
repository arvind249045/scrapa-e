"""Regression suite for the research session ledger.

Runs on Laptop B with no runtime deps (scrapling/lxml/mcp are stubbed).

    python tests/test_research_session.py

Exits non-zero on any failure.
"""
import glob
import json
import os
import sys
import tempfile
import time
import types

try:
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    # Piped over stdin inside the container, where the repo lives at /app.
    REPO = "/app"

DATASETS = tempfile.mkdtemp(prefix="mcpdatasets_")
os.environ["MCP_JOBS_DIR"] = tempfile.mkdtemp(prefix="mcpjobs_")
os.environ["MCP_SESSIONS_DIR"] = DATASETS
os.environ["MCP_TOOL_TIMEOUT_SECONDS"] = "1"
os.environ["MCP_BACKGROUND_TIMEOUT_SECONDS"] = "20"
os.environ["MCP_MAX_CONCURRENT_TOOLS"] = "8"
os.environ["MCP_SESSION_IDLE_SECONDS"] = "3"
os.environ["MCP_SESSION_REAP_INTERVAL"] = "1"


# Stubs are duplicated rather than imported from test_server_logic: that module is
# a script, so importing it would RUN the whole other suite — whose saturation
# test fills the tool pool and breaks this one.
class _Image:
    def __init__(self, data=None, format=None):
        self.data, self.format = data, format


class _FastMCP:
    def __init__(self, *a, **k):
        pass

    def tool(self, *a, **k):
        return lambda fn: fn

    def run(self, *a, **k):
        pass


def _stub(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


_stub("lxml")
_stub("lxml.html",
      fromstring=lambda s: (_ for _ in ()).throw(RuntimeError("lxml stub")),
      tostring=lambda *a, **k: "")
sys.modules["lxml"].html = sys.modules["lxml.html"]
_stub("markdownify", markdownify=lambda *a, **k: "")
_stub("mcp")
_stub("mcp.server")
_stub("mcp.server.fastmcp", FastMCP=_FastMCP, Image=_Image)
_stub("scrapling", Fetcher=object, StealthyFetcher=object)
# server.py pins scrapling's fingerprint Chrome version by reaching into this
# submodule. Stub the whole path so the real patch branch is exercised rather than
# its except-fallback.
_stub("scrapling.engines")
_stub("scrapling.engines.toolbelt")
_stub("scrapling.engines.toolbelt.fingerprints", chromium_version=149, chrome_version=149)
sys.modules["scrapling"].engines = sys.modules["scrapling.engines"]
sys.modules["scrapling.engines"].toolbelt = sys.modules["scrapling.engines.toolbelt"]
sys.modules["scrapling.engines.toolbelt"].fingerprints = sys.modules["scrapling.engines.toolbelt.fingerprints"]

sys.path.insert(0, REPO)
import server  # noqa: E402

FAILS = []


def check(label, got, want):
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label}")
    if not ok:
        print(f"        got={got!r}\n        want={want!r}")
        FAILS.append(label)


def check_true(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        if detail:
            print(f"        {detail}")
        FAILS.append(label)


def page(url, words=5, title="T"):
    """A result shaped like what scrape_to_markdown returns."""
    return {"url": url, "title": title, "markdown": "word " * words,
            "content": "word " * words, "word_count": words,
            "fetcher": "fast", "status_code": 200}


PROMPT = "Find me the top 40 protein bar brands and their pricing"

# ------------------------------------------------------------------ open
print("\n[Session] open captures the user prompt")
started = server.start_research_session(user_prompt=PROMPT, label="protein-bars")
SID = started["session_id"]
check_true("session_id minted", SID.startswith("sess_"), started)
check("status active", started["status"], "active")
check("prompt captured", started["captured_prompt"], True)
check_true("dataset path is under MCP_SESSIONS_DIR",
           started["dataset_path"].startswith(DATASETS), started)

# ------------------------------------------------------------------ capture
print("\n[Session] scrapes are auto-captured with no session_id threading")
for i in range(3):
    server._record_in_session("scrape_to_markdown", page(f"https://a{i}.com", words=10 + i))

st = server.research_session_status()
check("3 pages captured", st["pages_captured"], 3)
check("word total accumulated", st["words_captured"], 10 + 11 + 12)
check("prompt visible mid-run", st["user_prompt"], PROMPT)
check_true("status returns URLs but no bodies",
           "markdown" not in json.dumps(st), "status must stay cheap to call")

print("\n[Session] container results (batch_scrape / crawl_site) fan out")
server._record_in_session("batch_scrape", {
    "results": [page("https://b1.com", 7), page("https://b2.com", 8),
                {"url": "https://bad.com", "error": "boom"}],
    "errors": [{"url": "https://bad.com", "error": "boom"}],
})
st = server.research_session_status()
check("only successful pages captured", st["pages_captured"], 5)
check_true("failed URL recorded as an error", st["errors"] >= 1, st)

print("\n[Session] duplicate URLs are folded, not double-stored")
server._record_in_session("scrape_to_markdown", page("https://a0.com", words=99))
st = server.research_session_status()
check("dedup held page count", st["pages_captured"], 5)
check("duplicate counted", st["duplicates_skipped"], 1)

print("\n[Session] bookkeeping tools are not mistaken for research data")
before = server.research_session_status()["pages_captured"]
server._record_in_session("check_scrape_job", {"job_id": "job_x", "items": [{"a": 1}]})
server._record_in_session("scrape_to_markdown", {"job_id": "job_y", "status": "processing"})
server._record_in_session("scrape_to_markdown", {"status": "failed", "error": "nope"})
check("job descriptors ignored", server.research_session_status()["pages_captured"], before)

# ------------------------------------------------------------------ memory
print("\n[Session] page bodies stream to disk, not RAM")
_s = server._sessions[SID]
check_true("in-memory index holds no markdown",
           all("markdown" not in v for v in _s["pages_index"].values()),
           _s["pages_index"])
jsonl = os.path.join(DATASETS, SID, "pages.jsonl")
check_true("pages.jsonl exists", os.path.exists(jsonl))
with open(jsonl, encoding="utf-8") as f:
    lines = [json.loads(l) for l in f if l.strip()]
check("one jsonl line per captured page", len(lines), 5)
check_true("jsonl carries the markdown", all(l["markdown"] for l in lines))

# ------------------------------------------------------------------ seal
print("\n[Session] seal consolidates into ONE dataset.json")
sealed = server.finalize_research_session(note="done researching")
check("sealed", sealed["status"], "sealed")
check("seal reports page total", sealed["totals"]["pages"], 5)
check_true("seal ack stays small", len(json.dumps(sealed)) < 2000,
           f"{len(json.dumps(sealed))} chars")
check_true("ack contains no page markdown", "word word" not in json.dumps(sealed), sealed)

with open(sealed["dataset_path"], encoding="utf-8") as f:
    bundle = json.load(f)
check("bundle has the prompt", bundle["user_prompt"], PROMPT)
check("bundle has the label", bundle["label"], "protein-bars")
check("bundle has every page", len(bundle["pages"]), 5)
check("bundle lists every URL", len(bundle["urls"]), 5)
check_true("bundle pages carry full markdown", all(p["markdown"] for p in bundle["pages"]))
check_true("bundle records the closing note", "done researching" in bundle["intents"], bundle["intents"])
check_true("bundle records tool call trail", len(bundle["tool_calls"]) >= 4, bundle["tool_calls"])
check_true("bundle records errors", len(bundle["errors"]) >= 1, bundle["errors"])

print("\n[Session] sealing twice is idempotent, not destructive")
again = server.finalize_research_session(session_id=SID)
check("second seal reports already_sealed", again["status"], "already_sealed")
with open(sealed["dataset_path"], encoding="utf-8") as f:
    check("dataset still intact", len(json.load(f)["pages"]), 5)

# ------------------------------------------------------------------ auto-open
print("\n[Session] scraping with no open session auto-opens one")
check_true("no active session after seal", server._active_session_id is None)
server._record_in_session("scrape_to_markdown", page("https://orphan.com", 4))
auto = server.research_session_status()
check_true("auto session opened", auto["session_id"] != SID, auto)
check("orphan page captured", auto["pages_captured"], 1)
check_true("auto session has no prompt", auto["user_prompt"] is None,
           "prompt can only arrive via start_research_session")
AUTO_SID = auto["session_id"]

# ------------------------------------------------------------------ isolation
print("\n[Session] a new run supersedes the old one instead of braiding")
second = server.start_research_session(user_prompt="different question", label="run-2")
check_true("new session id", second["session_id"] != AUTO_SID, second)
check("previous auto session was sealed",
      server._sessions[AUTO_SID]["status"], "sealed")
check("superseded reason recorded",
      server._sessions[AUTO_SID]["seal_reason"], "superseded")
server._record_in_session("scrape_to_markdown", page("https://run2.com", 6))
check("run 2 sees only its own page",
      server.research_session_status()["pages_captured"], 1)
prev = json.load(open(os.path.join(DATASETS, AUTO_SID, "dataset.json"), encoding="utf-8"))
check("run 1 dataset untouched by run 2", [p["url"] for p in prev["pages"]], ["https://orphan.com"])

# ------------------------------------------------------------------ reaper
print("\n[Session] idle sessions seal themselves (agent may never call finalize)")
IDLE_SID = server.research_session_status()["session_id"]
print(f"  (waiting {server.SESSION_IDLE_SECONDS + 3}s for the reaper)")
time.sleep(server.SESSION_IDLE_SECONDS + 3)
check("idle session auto-sealed", server._sessions[IDLE_SID]["status"], "sealed")
check("seal reason is idle_timeout", server._sessions[IDLE_SID]["seal_reason"], "idle_timeout")
idle_ds = os.path.join(DATASETS, IDLE_SID, "dataset.json")
check_true("idle dataset written to disk", os.path.exists(idle_ds))
check("idle dataset kept its page",
      [p["url"] for p in json.load(open(idle_ds, encoding="utf-8"))["pages"]],
      ["https://run2.com"])

# ------------------------------------------------------------------ caps
print("\n[Session] caps and guards")
server.start_research_session(user_prompt="cap test")
_sid = server._active_session_id
_orig = server.MAX_PAGE_CHARS
server.MAX_PAGE_CHARS = 50
server._record_in_session("scrape_to_markdown",
                          {"url": "https://big.com", "markdown": "x" * 500, "word_count": 1})
server.MAX_PAGE_CHARS = _orig
with open(os.path.join(DATASETS, _sid, "pages.jsonl"), encoding="utf-8") as f:
    rec = json.loads(f.readline())
check("oversized page truncated", len(rec["markdown"]), 50)
check_true("truncation flagged", rec["truncated"], rec)

server._record_in_session("scrape_to_markdown", {"markdown": "no url here"})
check("page with no URL is skipped", server.research_session_status()["pages_captured"], 1)

print("\n[Session] status/finalize with nothing open are handled")
server.finalize_research_session()
check("finalize with no session", server.finalize_research_session()["status"], "no_session")
check("status with no session", server.research_session_status()["status"], "no_session")
check("unknown session id", server.research_session_status(session_id="sess_nope")["status"], "not_found")

print("\n[Session] capture failure never breaks a scrape")
_broken = server._append_page_locked
server._append_page_locked = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk on fire"))
try:
    server._record_in_session("scrape_to_markdown", page("https://safe.com"))
    print("  PASS  _record_in_session swallowed a storage failure")
except Exception as exc:
    check_true("_record_in_session swallowed a storage failure", False, str(exc))
finally:
    server._append_page_locked = _broken

print("\n[Session] session control survives a saturated tool pool")
# Regression: these tools used to run through the gated pool, so a server busy
# with slow scrapes rejected start/seal with server_saturated — losing the dataset
# exactly when you most needed to save it.


def _hog():
    time.sleep(10)
    return "busy"


# Slots free as each hog FINISHES, and every submit costs 1s to time out. So the
# hog must outlive (slots x timeout) or the early ones release before the last is
# even submitted. Shrink the gate to 2 to keep the suite quick.
server.MCP_MAX_CONCURRENT_TOOLS = 2
_ = [server._run_with_timeout(f"sat{i}", _hog) for i in range(2)]
_blocked = server._run_with_timeout("canary", lambda: {"ok": True})
check("pool really is saturated", _blocked.get("error"), "server_saturated")
_sat = server.start_research_session(user_prompt="opened under load")
check_true("start works while saturated", "session_id" in _sat, _sat)
check_true("status works while saturated",
           "pages_captured" in server.research_session_status(), "status blocked")
check("seal works while saturated",
      server.finalize_research_session()["status"], "sealed")

print("\n[Session] datasets are self-describing on disk")
found = sorted(os.path.basename(os.path.dirname(p)) for p in glob.glob(os.path.join(DATASETS, "*", "dataset.json")))
check_true("one dataset dir per sealed run", len(found) >= 4, found)
for d in glob.glob(os.path.join(DATASETS, "*", "meta.json")):
    with open(d, encoding="utf-8") as f:
        m = json.load(f)
    sid = os.path.basename(os.path.dirname(d))
    # NB: don't grep for the string "markdown" — it appears in the tool NAME
    # scrape_to_markdown inside the call trail. Check for page bodies instead.
    check_true(f"meta.json carries no pages array ({sid})", "pages" not in m, sorted(m))
    check_true(f"meta.json carries no page text ({sid})",
               "word word" not in json.dumps(m))
    check_true(f"meta.json still summarises pages ({sid})",
               "page_count" in m and "urls" in m, sorted(m))

print("\n[Mode] MINE vs RESEARCH is enforced by the server, not suggested")
# A real n8n run cost 1.4M tokens because 92% of the final prompt was accumulated
# page content. In a mining run the agent never needs that content in context — only
# recon shapes and its own script summaries — so mining caps unfiltered channels an
# order of magnitude tighter, while the curated channel keeps a normal budget.
_bulky = {"url": "https://x/list.csv", "word_count": 12000,
          "markdown": "Name,Ind,Sym\n" + ("ACME,W,ACM\n" * 4000)}

_r = server.start_research_session(user_prompt="what is X", label="r", mode="research")
check("research mode reported", _r["mode"], "research")
check("research cap", _r["result_cap_chars"], server.MCP_MAX_RESULT_CHARS)
check("scrape limit in research", server._result_limit("scrape_to_markdown"),
      server.MCP_MAX_RESULT_CHARS)

_m = server.start_research_session(user_prompt="get me all of X", label="m", mode="mine")
check("mine mode reported", _m["mode"], "mine")
check("mine cap is much tighter", _m["result_cap_chars"], server.MCP_MINE_RESULT_CHARS)
check_true("mine cap really is tighter",
           server.MCP_MINE_RESULT_CHARS < server.MCP_MAX_RESULT_CHARS)
check("scrape tools are capped hard in mine",
      server._result_limit("scrape_to_markdown"), server.MCP_MINE_RESULT_CHARS)
check("the curated channel stays open in mine",
      server._result_limit("run_custom_playwright_script"), server.MCP_MAX_RESULT_CHARS)

_scraped = server._cap_result(_bulky, server._result_limit("scrape_to_markdown"), mine=True)
_scripted = server._cap_result(_bulky, server._result_limit("run_custom_playwright_script"))
check_true("mine withholds page content",
           len(json.dumps(_scraped)) < len(json.dumps(_scripted)) / 3,
           (len(json.dumps(_scraped)), len(json.dumps(_scripted))))
check_true("mine truncation says content is on disk, not to re-scrape",
           "MINE MODE" in _scraped["markdown"] and "mcp_save" in _scraped["markdown"],
           _scraped["markdown"][-260:])
check_true("scalars survive capping", _scraped["word_count"] == 12000)

check("mode surfaces mid-run", server.research_session_status()["mode"], "mine")
check("an unknown mode falls back to research",
      server.start_research_session(user_prompt="x", mode="nonsense")["mode"], "research")

server.start_research_session(user_prompt="x", label="bundle-mode", mode="mine")
_sealed = server.finalize_research_session()
with open(_sealed["dataset_path"], encoding="utf-8") as _f:
    check("the dataset records how it was gathered", json.load(_f)["mode"], "mine")

_small = {"job_id": "j", "status": "processing"}
check("small results pass through untouched in both modes",
      server._cap_result(_small, server.MCP_MINE_RESULT_CHARS, mine=True), _small)

print("\n[Library] a script that works is kept, so the next run does not rewrite it")
# Scripts used to be written to /tmp/custom_scraper.py and overwritten by the next
# call, so a harvest that took four LLM round trips to get right was destroyed the
# moment it succeeded. Keeping it lets the agent re-run proven work for one tool call
# — and lets a workflow hit it over HTTP with no LLM at all.
check("library starts empty", server.list_scripts()["count"], 0)
check_true("empty library says what to do",
           "publish_workflow" in server.list_scripts()["hint"])

_m = server._save_script("print('nifty')", "Harvest full NIFTY500 financials",
                         "camoufox", stats={"last_rows": 500})
check("saved under a slug of the description",
      _m["name"], "harvest_full_nifty500_financials")
check("row count recorded", _m.get("last_rows"), 500)
check("run counter starts at 1", _m["runs"], 1)
check("re-saving the same script bumps runs",
      server._save_script("print('v2')", "Harvest full NIFTY500 financials",
                          "camoufox")["runs"], 2)
check_true("an UNDESCRIBED script is not saved — the library must stay searchable",
           server._save_script("x", "", "camoufox") is None)
check_true("also not saved when description is whitespace",
           server._save_script("x", "   ", "camoufox") is None)

server._save_script("print('d2c')", "Indian D2C store platforms and SKU counts", "camoufox")
_all = server.list_scripts()
check("both scripts listed", _all["count"], 2)
check_true("catalogue carries NO code — it must stay cheap to call",
           all("code" not in s for s in _all["scripts"]), _all["scripts"])
check("search narrows by words",
      [s["name"] for s in server.list_scripts(query="nifty financials")["scripts"]],
      ["harvest_full_nifty500_financials"])
check("search that matches nothing returns nothing",
      server.list_scripts(query="zzz nothing")["count"], 0)

_g = server.get_script("harvest_full_nifty500_financials")
check("get_script returns the LATEST code", _g["code"], "print('v2')")
check_true("get_script carries the description", "NIFTY500" in _g["description"])
_bad = server.get_script("does_not_exist")
check_true("unknown script explains itself and lists options",
           "error" in _bad and _bad["available"], _bad)

_sdir = os.path.join(DATASETS, "scripts")
check_true("code and metadata both on disk",
           {"harvest_full_nifty500_financials.py",
            "harvest_full_nifty500_financials.json"} <= set(os.listdir(_sdir)),
           sorted(os.listdir(_sdir)))
check_true("scripts live under the dataset root so /files can serve them",
           os.path.realpath(_sdir).startswith(os.path.realpath(DATASETS)))

print("\n[Script guards] a run where everything failed is not a success")
# Real failure: 49 of 49 URLs threw, yet the tool returned status "success", saved the
# script to the library as a working harvest, and the agent handed the workflow a
# confident summary over an empty dataset.
_all_failed = {"records": 0, "failures": 49, "planned_urls": 49}
check_true("49/49 failed is detected",
           bool(server._looks_like_total_failure(_all_failed)), _all_failed)
check_true("the reason names the counts",
           "49" in server._looks_like_total_failure(_all_failed))
check("partial success is still success",
      server._looks_like_total_failure({"records": 260, "failures": 240}), None)
check("clean success untouched",
      server._looks_like_total_failure({"ok": 500, "failed": 0}), None)
check("a summary with no counters is not judged",
      server._looks_like_total_failure({"note": "done"}), None)
check_true("failures given as a list also count",
           bool(server._looks_like_total_failure({"records": 0, "failures": [1, 2, 3]})))
check("non-dict output is ignored", server._looks_like_total_failure("text"), None)

print("\n[Workflow publication] scratch code cannot masquerade as a reusable API")
_artifact = os.path.join(DATASETS, "verified.json")
with open(_artifact, "w", encoding="utf-8") as _f:
    json.dump({"ok": True}, _f)
_spec = {
    "source": "live example API",
    "scope": "all entities returned by live discovery",
    "discovery": "fetch the live entity catalogue on every run",
    "pagination": "follow every page until the API reports no next page",
    "checkpointing": "write each page and resume from the last completed page",
    "outputs": ["consolidated JSON"],
    "success_criteria": {"min_records": 1, "max_failures": 0},
}
_proof = {
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": "2026-08-06T12:00:00Z",
    "records_written": 35,
    "artifacts": [_artifact],
    "scope": {"discovered": 3, "processed": 3, "failed": 0},
}
_reusable_code = "params = mcp_params({})\nmcp_save({'workflow_complete': True})"
check("a complete live run satisfies the publication gate",
      server._workflow_publication_issues(_reusable_code, _spec, _proof), [])
_throwaway_issues = server._workflow_publication_issues(
    "mcp_save({'records': 1})", {}, {"records": 1}
)
check_true("a throwaway script is rejected with multiple actionable reasons",
           len(_throwaway_issues) >= 8, _throwaway_issues)
check_true("hardcoded inputs are named explicitly",
           any("mcp_params" in issue for issue in _throwaway_issues), _throwaway_issues)
_incomplete = dict(_proof, scope={"discovered": 10, "processed": 8, "failed": 0})
check_true("unaccounted discovered units block publication",
           any("account" in issue for issue in
               server._workflow_publication_issues(_reusable_code, _spec, _incomplete)))
_missing_artifact = dict(_proof, artifacts=[os.path.join(DATASETS, "missing.json")])
check_true("claimed artifacts must really exist",
           any("must exist" in issue for issue in
               server._workflow_publication_issues(_reusable_code, _spec, _missing_artifact)))

# Exercise the public tool, including the injected helper prelude and subprocess. This
# catches a failure that validator-only tests cannot: a candidate may verify correctly
# but never reach _save_script because the wrapper lost its publication arguments.
_drain_deadline = time.time() + 12
while server._active_tools and time.time() < _drain_deadline:
    time.sleep(0.1)
server.MCP_MAX_CONCURRENT_TOOLS = 8
server.MCP_TOOL_TIMEOUT_SECONDS = 10
_publish_code = f'''import json
import os
from datetime import datetime, timezone
params = mcp_params({{}})
artifact = os.path.join({DATASETS!r}, "published-live.json")
with open(artifact, "w", encoding="utf-8") as handle:
    json.dump({{"value": params.get("value", 1)}}, handle)
mcp_save({{
    "status": "success",
    "workflow_complete": True,
    "source_fetched_at": datetime.now(timezone.utc).isoformat(),
    "records_written": 1,
    "artifacts": [artifact],
    "scope": {{"discovered": 1, "processed": 1, "failed": 0}},
}})
'''
_published = server.publish_workflow(
    name="verified_live_workflow",
    description="Fetch and export the complete live example dataset",
    script_code=_publish_code,
    workflow_spec=_spec,
    params={"value": 7},
    engine="chromium",
    timeout_seconds=10,
)
check("publish_workflow runs and saves the verified candidate",
      _published.get("saved_as"), "verified_live_workflow")
_published_meta = server._load_script("verified_live_workflow")
check("published metadata is stamped verified",
      _published_meta.get("publication_status"), "verified")
check_true("published metadata carries a SHA-256 code identity",
           len(_published_meta.get("code_sha256") or "") == 64, _published_meta)

print("\n[Script guards] JS in a non-raw Python string is caught before it runs")
# Python converts \n inside a plain string, so the browser receives a regex literal
# split across two lines: "unterminated regular expression literal", every page.
_bad = 'rec = page.evaluate("""() => document.body.innerText.split(/\\n+/)""")'
_warn = server._check_js_escaping(_bad)
check_true("non-raw block with \\n is flagged", bool(_warn), _warn)
check_true("the warning names the line", "line 1" in _warn[0], _warn)
check_true("the warning gives the fix", 'r"""' in _warn[0], _warn)
check("a RAW block is not flagged",
      server._check_js_escaping('x = r"""() => y.split(/\\n+/)"""'), [])
check("a block with no escapes is not flagged",
      server._check_js_escaping('x = """plain text"""'), [])
check("\\s alone is harmless and not flagged",
      server._check_js_escaping('x = """y.replace(/\\s+/g, " ")"""'), [])
check_true("single-quoted triple blocks are checked too",
           bool(server._check_js_escaping("x = '''a.split(/\\t/)'''")))

print("\n" + "=" * 62)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("ALL CHECKS PASSED")
