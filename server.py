"""
Scrapling MCP Server & Enterprise High-Throughput Bulk Scraping Engine
======================================================================
An MCP (Streamable HTTP) server exposing Scrapling-powered scraping tools to
AI agents (n8n, Claude, etc.), plus a background job engine for work that
cannot complete inside the foreground timeout budget.

MCP Tools:
   1. scrape_to_markdown         — Fast HTTP fetch → LLM-ready markdown (default workhorse)
   2. scrape_stealth             — Anti-bot bypass (Camoufox StealthyFetcher)
   3. scrape_dynamic             — JS-rendered pages (headless Chromium)
   4. screenshot                 — Visual page capture (returns image to AI)
   5. batch_scrape               — Concurrent multi-URL scraping
   6. crawl_site                 — Multi-page BFS crawler
   7. extract_structured         — CSS pattern-based structured extraction
   8. start_bulk_scrape_job      — Enterprise async batch jobs (returns job_id)
   9. check_scrape_job           — Poll a background job for results
  10. run_custom_playwright_script — Run an isolated custom Playwright script
  11. start_research_session     — Open a capture session (pass the user prompt!)
  12. finalize_research_session  — Seal the session into one dataset.json
  13. research_session_status    — Progress counters, no page bodies
  14. browser_open               — Open the watchable visual browser
  15. browser_observe            — Annotated screenshot + numbered element index
  16. browser_act                — Act on an element by NUMBER, get a new observation
  17. browser_read_text          — Cheap text read of the current page
  18. browser_console            — JS errors from the browser session
  19. browser_close              — Tear down the browser session
  20. execute_browser_script     — Raw Playwright escape hatch
  21. publish_workflow           — Verify and publish a complete reusable scraper

Visual Browser Automation (see-think-act):
  browser_observe boxes and NUMBERS every interactive element in the viewport and
  returns that screenshot plus a matching text index. browser_act then operates on
  a number — never a CSS selector — and returns a fresh observation. One tool call
  per loop iteration.

  Selectors are the reason naive browser agents fail: they must be guessed against
  a page the model cannot see. Numbering what is visibly on screen removes the
  guess entirely.

  The browser is HEADFUL on the container's virtual display, so a run is watchable
  live over noVNC at :6080. Scraping never touches the display — every fetcher is
  headless, and entrypoint.sh treats the display as best-effort so a display
  failure cannot take the scraping API down.

Research Session Ledger:
  Every scrape is appended to the active research session and consolidated, on
  seal, into ONE reconciliation JSON at <MCP_SESSIONS_DIR>/<session_id>/dataset.json
  containing the user's prompt, every URL touched and the full markdown of every
  page. A deep-research run then leaves behind a reusable dataset instead of
  evaporating with the conversation.

  Sessions resolve by IDLE WINDOW, not by MCP transport id — n8n may open a fresh
  transport per tool call, which would shatter one run into forty single-page
  sessions. Consequence: one research run at a time per server.

  The dataset is NOT agent-facing. Tools return small acknowledgements only.

Operational invariants (DO NOT BREAK):
  * HTML is ALWAYS extracted via _get_html(res). Scrapling's res.text is empty;
    the real bytes live in res.body.
  * The SERP failover quality gate checks POST-MARKDOWN word count, never raw
    HTML length. Google returns ~90KB of JS shell with ~13 visible words.
  * MCP_TOOL_TIMEOUT_SECONDS is hard-capped at 25s. n8n aborts MCP calls at 60s,
    so anything slower MUST offload to a background job and return a job_id.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

from lxml import html as lxml_html
from lxml.html import tostring as lxml_tostring
from markdownify import markdownify as md

import mcp_oauth  # local: OAuth 2.1 for clients that cannot use a static token

try:
    # Import MCP before Scrapling. Scrapling's current dependency chain installs
    # the MCP 2 type package first; importing Scrapling before the pinned v1 SDK
    # can resolve that incompatible namespace even after the package is removed.
    from mcp.server.fastmcp import FastMCP, Image
except (ModuleNotFoundError, ImportError) as _exc:
    try:
        import importlib.metadata as _md
        _installed = _md.version("mcp")
    except Exception:
        _installed = "unknown"
    raise SystemExit(
        f"FATAL: cannot import mcp.server.fastmcp ({_exc}).\n"
        f"       Installed mcp version: {_installed}\n"
        f"       This server targets the pinned mcp 1.x FastMCP API.\n"
        f"       Do NOT drop back to 1.3.0: it predates streamable-HTTP and silently\n"
        f"       reverts the server to deprecated SSE-only, which breaks n8n."
    ) from _exc

# ---------------------------------------------------------------------------
# Scrapling fingerprint version pin — MUST run before scrapling is imported
# ---------------------------------------------------------------------------
# scrapling 0.4.12 declares Chrome/Chromium 149, but the bundled browserforge
# fingerprint database has no data for it. Importing scrapling then dies inside
# scrapling/engines/_browsers/_config_tools.py, which calls generate_headers() at
# module scope:
#     ValueError: No headers based on this input can be generated.
#
# This block used to sit AFTER `from scrapling import ...`, which made it useless:
# it could never prevent the import failure it exists to prevent. In the container
# that was masked because the Dockerfile sed-patches the installed file, so the
# import already succeeded. Running in an unpatched environment exposed it.
#
# Patching the leaf fingerprints module first is safe — it does not pull in the
# browser engines — and the values are then in place when scrapling proper loads.
try:
    import scrapling.engines.toolbelt.fingerprints as _fp

    _fingerprint_version = os.environ.get("SCRAPLING_FINGERPRINT_VERSION")
    if _fingerprint_version:
        _fp.chromium_version = int(_fingerprint_version)
        _fp.chrome_version = int(_fingerprint_version)
        _FINGERPRINT_PIN = f"applied ({_fingerprint_version})"
    else:
        _FINGERPRINT_PIN = "not requested"
except Exception as _pin_exc:  # noqa: BLE001 - never block startup for a workaround
    _FINGERPRINT_PIN = f"skipped ({type(_pin_exc).__name__}: {_pin_exc})"

from scrapling import Fetcher, StealthyFetcher  # noqa: E402 - must follow the pin

try:
    from mcp.server.fastmcp import FastMCP, Image
except ModuleNotFoundError as _exc:
    # mcp 2.0 removed this import path. A bare traceback here reads as "the server is
    # broken" when the actual problem is a dependency resolving outside its supported
    # range — so say which range, and say why the obvious downgrade is wrong.
    try:
        import importlib.metadata as _md
        _installed = _md.version("mcp")
    except Exception:
        _installed = "unknown"
    raise SystemExit(
        f"FATAL: cannot import mcp.server.fastmcp ({_exc}).\n"
        f"       Installed mcp version: {_installed}\n"
        f"       This server targets the mcp 1.x FastMCP API. Version 2.x restructured\n"
        f"       that import path, so requirements.txt pins mcp[cli]>=1.9.0,<2.0.0.\n"
        f"       Rebuild with --build-arg or reinstall inside that range.\n"
        f"       Do NOT drop back to 1.3.0: it predates streamable-HTTP and silently\n"
        f"       reverts the server to deprecated SSE-only, which breaks n8n."
    ) from _exc

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
)
log = logging.getLogger("scraper-mcp")
log.info("Scrapling fingerprint pin (Chrome 132): %s", _FINGERPRINT_PIN)

SERVER_HOST = "0.0.0.0"
try:
    SERVER_PORT = int(os.environ.get("PORT", "8000"))
except (TypeError, ValueError):
    SERVER_PORT = 8000

# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------
# Full guide for agents, served at GET /readme. The short version below is sent to every
# MCP client at connect time, so an agent learns how to use scrapa before its first call.
AGENT_GUIDE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SCRAPA_AGENT_GUIDE.md")
MCP_INSTRUCTIONS = """Scrapa is a hosted scraping engine (Scrapling, Camoufox, Playwright). Outbound traffic
leaves through an Indian mobile IP (Tailscale exit node), so Indian government portals such as GeM work.

Start here:
1. list_scripts() before writing anything. run_saved_script(name, params) re-runs a verified workflow.
2. Tender feeds: tender_leads_router is one call over 58 Indian tender sites (GeM, CPPP, state and UT
   portals, IT department pages) that returns only new leads in one de-duplicated schema; mode=snapshot
   gives every open tender. Single sources: gem_new_bids_listener, cppp_new_tenders_listener,
   doitc_rajasthan_new_tenders_listener, nic_gep_tenders_listener (base_url of any NIC GePNIC portal),
   html_tender_page_listener (url of any tender page). Each keeps a full-state ledger and returns only
   new tenders. Pass {"since": "<as_of from your last call>"} to get everything new since then. Full
   ledgers: /files/govt-tenders/<source>/state/ledger.csv (sources: gem, cppp, doitc-rajasthan,
   nic/<host>, pages/<slug>).
3. One page: scrape_to_markdown. Bulk or API-backed data: run_custom_playwright_script (check the raw HTML
   first; if the value is not in it, replay the XHR/JSON call instead of writing selectors). Captchas or
   logins: browser_open, where a human can take over over VNC. Jobs over 25s return a job_id for
   check_scrape_job.
4. Reusable harvests go through publish_workflow. Tender and lead harvesters must be incremental: crawl
   everything only when no state exists, then fetch only what is new.

Rules: the data volume is 0.45 GB, so never bulk-download files (PDFs and the like); record links. Keep
parallelism at 6 workers or fewer. Full guide, including the HTTP API: GET /readme with the same token."""

mcp = FastMCP(
    "Scrapling Web Scraper & Enterprise Engine",
    instructions=MCP_INSTRUCTIONS,
    host=SERVER_HOST,
    port=SERVER_PORT,
)

# Noise tags stripped before text/markdown extraction.
#
# select/option/datalist earn their place from a live measurement: DuckDuckGo's HTML
# endpoint (SERP tier 3, which now answers nearly every search) wraps its region and
# time filters in <select>, so every single search result was arriving with ~60 lines
# of "All Regions / Argentina / Australia / ..." ahead of the actual results —
# inflating word_count, burying the answer, and costing tokens on every query.
#
# Form widgets are never article content, and extract_structured is unaffected: it
# parses raw HTML with its own selectors rather than going through here.
BOILERPLATE_TAGS = {
    "script", "style", "nav", "footer", "aside",
    "noscript", "svg", "iframe", "header",
    "select", "option", "datalist",
}

# ---------------------------------------------------------------------------
# Timeout & concurrency budget
# ---------------------------------------------------------------------------
# Hard ceiling for foreground tool execution. n8n aborts MCP calls at 60s, so
# this is capped at 25s no matter what the environment asks for.
MCP_TOOL_TIMEOUT_SECONDS = max(1, min(int(os.environ.get("MCP_TOOL_TIMEOUT_SECONDS", "25")), 25))

# How long a custom script may run. Nothing is waiting on it — the agent has already
# been handed a job_id and moved on — so a tight bound protects nobody and costs the
# whole harvest. It was hardcoded at 300s, which killed a 500-company run at 260.
MCP_SCRIPT_TIMEOUT_SECONDS = int(os.environ.get("MCP_SCRIPT_TIMEOUT_SECONDS", "1800"))

# Saved scripts are production workflows, not MCP foreground calls. They may need to
# discover and crawl tens of thousands of records before exporting one snapshot, so
# they get a separate long-running budget. This is the key distinction that lets an
# agent write the workflow once and every later HTTP run execute it without an LLM or
# a human manually driving chunks.
SAVED_SCRIPT_TIMEOUT_SECONDS = int(
    os.environ.get("SAVED_SCRIPT_TIMEOUT_SECONDS", "43200")
)

# How many HTTP saved-script runs execute at once, each in its own subprocess. These
# used to share the 10-thread bulk pool with the finishers of offloaded tools, so on
# 2026-09-29 a burst of saved-script calls filled all 10 threads with runs waiting on
# inner jobs whose finishers were queued behind them: 627 jobs stuck, zero CPU.
SAVED_SCRIPT_MAX_CONCURRENT = int(os.environ.get("SAVED_SCRIPT_MAX_CONCURRENT", "24"))

# Ceiling for work offloaded to the background after exceeding the foreground limit.
#
# DERIVED, not independent: this used to be a flat 600s while the subprocess above was
# capped at 300s, so the two limits silently disagreed and the shorter one won. Forcing
# it to exceed the script budget means that class of bug cannot recur.
MCP_BACKGROUND_TIMEOUT_SECONDS = max(
    int(os.environ.get("MCP_BACKGROUND_TIMEOUT_SECONDS", "600")),
    MCP_SCRIPT_TIMEOUT_SECONDS + 120,
)

# A single stealth fetch must finish well inside the foreground budget, otherwise
# it burns the entire tool allowance before _run_with_timeout can even react.
STEALTH_FETCH_TIMEOUT_SECONDS = 20

# Offloaded futures keep occupying a worker for up to MCP_BACKGROUND_TIMEOUT_SECONDS.
# The pool is therefore sized for slow work, and admission is explicitly gated so a
# saturated server returns a truthful error instead of silently queueing calls that
# then "time out" without ever having run.
MCP_MAX_CONCURRENT_TOOLS = int(os.environ.get("MCP_MAX_CONCURRENT_TOOLS", "32"))

# ---------------------------------------------------------------------------
# Result size cap — the single biggest cost control in the system
# ---------------------------------------------------------------------------
# In an agent's ReAct loop every prior tool result is RESENT on every subsequent
# iteration, so a result's real cost is its size times the number of iterations
# that follow it. Measured on a real n8n run: 21 iterations, prompt growing
# 18KB -> 235KB, of which 92% was tool history. One 66KB result returned at
# iteration 3 cost ~1.2MB of resends by itself. Total: ~1.4M tokens for a job
# that needed maybe 150k.
#
# The full text is ALREADY persisted to the research session on disk, so the copy
# in the agent's context is pure duplication. Cap it and point at the file.
#
# Applied after session capture, so the dataset keeps everything and only the
# agent's view is trimmed. 0 disables.
MCP_MAX_RESULT_CHARS = int(os.environ.get("MCP_MAX_RESULT_CHARS", "4000"))
MCP_MAX_RESULT_ITEMS = int(os.environ.get("MCP_MAX_RESULT_ITEMS", "25"))

# MINE vs RESEARCH is a hard mode, not a suggestion.
#
# In a mining run the agent never legitimately needs page content in context: the
# only things it should read back are recon SHAPES and its own script summaries.
# Everything else belongs on disk. So mining caps unfiltered content channels an
# order of magnitude tighter than research does.
#
# The exception is a tool whose output the agent already curated itself —
# run_custom_playwright_script returns exactly what the script chose to mcp_save,
# so it keeps the normal budget and remains the sanctioned data channel.
MCP_MINE_RESULT_CHARS = int(os.environ.get("MCP_MINE_RESULT_CHARS", "600"))
_CURATED_TOOLS = {"run_custom_playwright_script", "execute_browser_script"}

MAX_BULK_URLS = int(os.environ.get("MAX_BULK_URLS", "500"))
MAX_STORED_JOBS = int(os.environ.get("MAX_STORED_JOBS", "200"))
JOB_TTL_SECONDS = int(os.environ.get("JOB_TTL_SECONDS", str(24 * 3600)))

# ---------------------------------------------------------------------------
# Security — mandatory before this server is reachable from anywhere but localhost
# ---------------------------------------------------------------------------
# MCP_AUTH_TOKEN: when set, every request to /mcp and /sse must carry
#   Authorization: Bearer <token>
# Unset means NO authentication, which is only safe while the port is bound to a
# private network. Default-off deliberately: silently locking out a working n8n
# instance would be worse than an explicit warning at boot.
MCP_AUTH_TOKEN = os.environ.get("MCP_AUTH_TOKEN", "").strip()

# MCP_ALLOW_CODE_EXECUTION: execute_browser_script exec()s whatever string arrives,
# and run_custom_playwright_script writes it to disk and runs it as a subprocess — as
# root, inside a container with host network access. That is remote code execution by
# design, which is fine on a private network and catastrophic on a public tunnel.
#
# Defaults to ENABLED so nothing that works today stops working. Set it to 0 before
# exposing this server anywhere. The browser agent does NOT need it: browser_act
# operates on numbered elements precisely so arbitrary code is not required.
ALLOW_CODE_EXECUTION = os.environ.get("MCP_ALLOW_CODE_EXECUTION", "1").strip().lower() \
    not in ("0", "false", "no", "off")

# A PaaS gives every deployment a public hostname the moment it boots. The combination
# above — code execution on, no token — was a reasonable trade while port 8000 was
# bound to a laptop on a private LAN. On a public URL it is an open remote-code-
# execution endpoint running as root, and "we logged a warning at boot" is not a
# control. Nobody reads boot logs of a service that came up green.
#
# So on a detected platform deploy this fails closed and refuses to start, naming the
# one env var that fixes it. Refusing beats silently disabling code execution: the
# whole workflow here is run_custom_playwright_script, and a server that boots healthy
# but rejects every real call would waste far more time than a startup error does.
_PLATFORM_ENV_MARKERS = (
    "RAILWAY_ENVIRONMENT", "RAILWAY_SERVICE_ID", "RAILWAY_PROJECT_ID",
    "RENDER", "RENDER_SERVICE_ID", "FLY_APP_NAME", "DYNO",
    "KOYEB_APP_NAME", "WEBSITE_INSTANCE_ID", "K_SERVICE",
)
_detected_platform = next((k for k in _PLATFORM_ENV_MARKERS if os.environ.get(k)), None)
_public_override = os.environ.get("MCP_PUBLIC_DEPLOYMENT", "").strip().lower()
if _public_override in ("0", "false", "no", "off"):
    IS_PUBLIC_DEPLOYMENT = False          # explicit opt-out beats detection
elif _public_override in ("1", "true", "yes", "on"):
    IS_PUBLIC_DEPLOYMENT = True
else:
    IS_PUBLIC_DEPLOYMENT = bool(_detected_platform)

if IS_PUBLIC_DEPLOYMENT and ALLOW_CODE_EXECUTION and not MCP_AUTH_TOKEN:
    raise SystemExit(
        "\n"
        "═══════════════════════════════════════════════════════════════════════\n"
        " REFUSING TO START — this would be public remote code execution.\n"
        "═══════════════════════════════════════════════════════════════════════\n"
        f" Detected a hosted deployment ({_detected_platform or 'MCP_PUBLIC_DEPLOYMENT=1'}),\n"
        " which means this server gets a public hostname. But:\n"
        "\n"
        "   MCP_ALLOW_CODE_EXECUTION is on  (run_custom_playwright_script exec()s\n"
        "                                    arbitrary Python as root)\n"
        "   MCP_AUTH_TOKEN is NOT set       (so anyone who finds the URL can call it)\n"
        "\n"
        " Fix — set ONE of these on the service and redeploy:\n"
        "\n"
        "   MCP_AUTH_TOKEN=<a long random string>     <- keeps code execution, gated\n"
        "        generate with:  python -c \"import secrets;print(secrets.token_hex(32))\"\n"
        "        then send:      Authorization: Bearer <that token>\n"
        "\n"
        "   MCP_ALLOW_CODE_EXECUTION=0                <- no token, but no custom\n"
        "        scripts either; scraping and browser_act still work.\n"
        "\n"
        " To override this check deliberately (a private network that happens to set\n"
        " one of those platform variables), set MCP_PUBLIC_DEPLOYMENT=0.\n"
        "═══════════════════════════════════════════════════════════════════════\n"
    )

_CODE_EXECUTION_REFUSAL = {
    "status": "forbidden",
    "error": "code_execution_disabled",
    "message": "Arbitrary code execution is disabled (MCP_ALLOW_CODE_EXECUTION=0). "
               "Use browser_observe and browser_act, which work from numbered "
               "elements and need no code.",
}

# Thread pools
_browser_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="browser")
_bulk_job_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="bulk_job")
# HTTP saved-script runs. Separate from _bulk_job_pool so a burst of them can never
# starve other work, and they run the script directly (see _direct_run), so a run
# never waits on a job that needs another thread from any pool.
_saved_script_pool = ThreadPoolExecutor(
    max_workers=SAVED_SCRIPT_MAX_CONCURRENT, thread_name_prefix="saved_script"
)
# _background_finish only blocks on a future. It gets its own pool because queueing it
# on _bulk_job_pool let the waiters occupy every thread its finisher needed.
_offload_finish_pool = ThreadPoolExecutor(max_workers=64, thread_name_prefix="offload_finish")
_tool_timeout_pool = ThreadPoolExecutor(
    max_workers=MCP_MAX_CONCURRENT_TOOLS, thread_name_prefix="tool_timeout"
)
# Playwright's sync API is NOT thread-safe across threads. Every god-mode call must
# run on the SAME thread for the life of the process, so this pool has exactly one
# worker and is never resized.
_god_mode_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="godmode")

# Job store. Guarded by _jobs_lock — mutated from many pool threads concurrently.
_jobs_db: dict[str, dict] = {}
_jobs_lock = threading.RLock()

# Admission control for the foreground tool pool.
_active_tools = 0
_active_tools_lock = threading.Lock()

# Jobs are persisted here so results survive the `docker restart` that auto_sync.py
# performs on every deploy. (restart preserves the container filesystem; only a
# rebuild/recreate wipes it.)
JOBS_DIR = os.environ.get("MCP_JOBS_DIR", "/tmp/mcp_jobs")

# ---------------------------------------------------------------------------
# Research session ledger
# ---------------------------------------------------------------------------
# Every scrape that flows through the server is appended to the currently active
# research session. When the session goes idle (or is explicitly finalised) the
# whole thing is consolidated into ONE reconciliation JSON on disk: the user's
# prompt, every URL touched, and the full markdown of every page.
#
# The point is to stop paying for the same research twice. A deep-research run
# that costs 800k tokens leaves behind a reusable dataset instead of evaporating
# when the conversation ends.
#
# This dataset is deliberately NOT agent-facing. Tools return a small
# acknowledgement; the payload lands on disk for out-of-band use.
SESSIONS_ROOT = os.environ.get("MCP_SESSIONS_DIR", "/app/datasets")

# A session with no activity for this long is auto-sealed, so data still lands
# even when the agent never calls finalize_research_session.
SESSION_IDLE_SECONDS = int(os.environ.get("MCP_SESSION_IDLE_SECONDS", "900"))
SESSION_REAP_INTERVAL_SECONDS = int(os.environ.get("MCP_SESSION_REAP_INTERVAL", "60"))

MAX_SESSION_PAGES = int(os.environ.get("MAX_SESSION_PAGES", "1000"))
MAX_PAGE_CHARS = int(os.environ.get("MAX_PAGE_CHARS", "2000000"))

_sessions: dict[str, dict] = {}
_sessions_lock = threading.RLock()
_active_session_id: str | None = None


# ═══════════════════════════════════════════════════════════════════════════
# JSON SAFETY & JOB PERSISTENCE
# ═══════════════════════════════════════════════════════════════════════════

def _json_safe(value, _depth: int = 0):
    """Recursively coerce a value into something json.dump can handle.

    Critically, image-returning tools (screenshot, execute_browser_script) yield
    mcp Image objects. Storing one in _jobs_db would make check_scrape_job raise
    a TypeError at serialisation time and take the tool down with it.
    """
    if _depth > 12:
        return "<max recursion depth exceeded>"
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Image):
        return {
            "type": "image",
            "note": "Binary image omitted from the stored job payload. "
                    "Re-run the tool to receive the image inline.",
        }
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes of binary data>"
    if isinstance(value, dict):
        return {str(k): _json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v, _depth + 1) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _session_mode() -> str:
    """"mine" or "research" — set once by start_research_session."""
    with _sessions_lock:
        if _active_session_id:
            s = _sessions.get(_active_session_id)
            if s and s.get("status") == "active":
                return s.get("mode") or "research"
    return "research"


def _result_limit(tool_name: str) -> int:
    """How many characters this tool may return, given the run's mode."""
    if _session_mode() == "mine" and tool_name not in _CURATED_TOOLS:
        return MCP_MINE_RESULT_CHARS
    return MCP_MAX_RESULT_CHARS


# ---------------------------------------------------------------------------
# Script library
# ---------------------------------------------------------------------------
# Custom scripts used to be written to /tmp/custom_scraper.py and overwritten by the
# next call, so a script that took four LLM round trips to get right was destroyed
# the moment it succeeded. Every future run paid to rediscover it.
#
# Now a script that SUCCEEDS is saved with its description. Two consequences:
#
#   1. An agent can list the library and re-run a proven harvest without writing —
#      or even seeing — any code. That skips recon, pilot and the debug cycle, which
#      is where the tokens actually go.
#   2. A saved script is callable over plain HTTP (POST /scripts/<name>/run), so a
#      harvest that once needed an agent becomes an API with no LLM in it at all.
#
# Success needs no declaration from the model: exit code 0 plus an output file is an
# unambiguous signal, and a script that does not work throws.
def _scripts_dir() -> str:
    d = os.path.join(_sessions_root(), "scripts")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception as exc:
        log.warning("Could not create the script library dir: %s", exc)
    return d


def _script_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:60]
    return slug or f"script_{uuid.uuid4().hex[:8]}"


_WORKFLOW_SPEC_TEXT_FIELDS = (
    "source",
    "scope",
    "discovery",
    "pagination",
    "checkpointing",
)


def _workflow_publication_issues(
    code: str,
    workflow_spec: dict | None,
    result: object,
) -> list[str]:
    """Return every reason a successful scratch run is not publishable yet.

    This is deliberately a structural gate, not a claim that static analysis can prove
    a scraper correct. The live verification result proves what the candidate actually
    covered, while the stored contract gives future callers enough information to judge
    what "complete" means. A prose tool description alone is too easy for an agent to
    overlook when it is racing toward a one-off result.
    """
    issues: list[str] = []
    if not isinstance(workflow_spec, dict):
        return [
            "workflow_spec must be an object describing the reusable workflow contract."
        ]

    for field in _WORKFLOW_SPEC_TEXT_FIELDS:
        value = workflow_spec.get(field)
        if not isinstance(value, str) or not value.strip():
            issues.append(f"workflow_spec.{field} must be a non-empty string.")

    outputs = workflow_spec.get("outputs")
    if not isinstance(outputs, list) or not outputs or not all(
        isinstance(item, str) and item.strip() for item in outputs
    ):
        issues.append("workflow_spec.outputs must be a non-empty list of artifact descriptions.")

    criteria = workflow_spec.get("success_criteria")
    if not isinstance(criteria, dict):
        issues.append("workflow_spec.success_criteria must be an object.")
        criteria = {}
    min_records = criteria.get("min_records", 1)
    max_failures = criteria.get("max_failures", 0)
    if not isinstance(min_records, int) or isinstance(min_records, bool) or min_records < 0:
        issues.append("workflow_spec.success_criteria.min_records must be an integer >= 0.")
        min_records = 1
    if not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 0:
        issues.append("workflow_spec.success_criteria.max_failures must be an integer >= 0.")
        max_failures = 0

    if "mcp_params(" not in code:
        issues.append("published code must call mcp_params() instead of hardcoding run inputs.")
    if "mcp_save(" not in code:
        issues.append("published code must call mcp_save() with its verification result.")

    if not isinstance(result, dict):
        issues.append("the verification run must return an object through mcp_save().")
        return issues
    if result.get("status") not in ("success", "completed", "complete"):
        issues.append("verification result status must be success, completed, or complete.")
    if result.get("workflow_complete") is not True:
        issues.append("verification result must contain workflow_complete: true.")
    if not isinstance(result.get("source_fetched_at"), str) or not result.get(
        "source_fetched_at", ""
    ).strip():
        issues.append("verification result must contain a non-empty source_fetched_at timestamp.")

    records = result.get("records_written")
    if not isinstance(records, int) or isinstance(records, bool) or records < min_records:
        issues.append(
            "verification result records_written must be an integer >= "
            f"the declared minimum ({min_records})."
        )

    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts or not all(
        isinstance(item, str) and item.strip() for item in artifacts
    ):
        issues.append("verification result must contain a non-empty artifacts list of saved paths.")
    elif not all(
        os.path.realpath(item).startswith(os.path.realpath(_sessions_root()) + os.sep)
        for item in artifacts
    ):
        issues.append("every verification artifact must be saved under /app/datasets.")
    elif not all(os.path.isfile(item) for item in artifacts):
        issues.append("every verification artifact path must exist as a file after the live run.")

    scope = result.get("scope")
    if not isinstance(scope, dict):
        issues.append(
            "verification result scope must contain integer discovered, processed, and failed counts."
        )
    else:
        counts = {key: scope.get(key) for key in ("discovered", "processed", "failed")}
        for key, value in counts.items():
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                issues.append(f"verification result scope.{key} must be an integer >= 0.")
        if all(isinstance(value, int) and not isinstance(value, bool) for value in counts.values()):
            if counts["processed"] + counts["failed"] < counts["discovered"]:
                issues.append(
                    "verification result does not account for every discovered unit: "
                    "processed + failed is smaller than discovered."
                )
            if counts["failed"] > max_failures:
                issues.append(
                    f"verification result has {counts['failed']} failed units, above the "
                    f"declared maximum of {max_failures}."
                )
    return issues


def _workflow_verification_summary(result: dict) -> dict:
    """Keep proof useful and compact; never copy samples or records into metadata."""
    return {
        "workflow_complete": result.get("workflow_complete"),
        "source_fetched_at": result.get("source_fetched_at"),
        "records_written": result.get("records_written"),
        "scope": result.get("scope"),
        "artifacts": result.get("artifacts"),
    }


def _save_script(code: str, description: str, engine: str,
                 name: str | None = None, stats: dict | None = None) -> dict | None:
    """Persist a script that worked, alongside what it does and how it went."""
    if not description or not description.strip():
        # Without a description the library is unsearchable, so an undescribed script
        # is worth less than the disk it sits on.
        return None
    slug = _script_slug(name or description)
    meta = {
        "name": slug,
        "description": description.strip()[:600],
        "engine": engine,
        "saved_at": datetime.now().isoformat(),
        "runs": 1,
        "last_status": "success",
        "code_chars": len(code),
        "execution_mode": "complete_saved_workflow",
        "timeout_seconds": SAVED_SCRIPT_TIMEOUT_SECONDS,
        **(stats or {}),
    }
    d = _scripts_dir()
    try:
        existing_path = os.path.join(d, f"{slug}.json")
        if os.path.exists(existing_path):
            with open(existing_path, encoding="utf-8") as f:
                prev = json.load(f)
            meta["runs"] = int(prev.get("runs") or 0) + 1
            meta["first_saved_at"] = prev.get("first_saved_at") or prev.get("saved_at")
        with open(os.path.join(d, f"{slug}.py"), "w", encoding="utf-8") as f:
            f.write(code)
        with open(existing_path, "w", encoding="utf-8") as f:
            json.dump(_json_safe(meta), f, ensure_ascii=False, indent=2)
        log.info("Saved script '%s' to the library (%d chars).", slug, len(code))
        return meta
    except Exception as exc:
        log.warning("Could not save script '%s': %s", slug, exc)
        return None


def _load_script(name: str) -> dict | None:
    slug = _script_slug(name)
    d = _scripts_dir()
    code_path, meta_path = os.path.join(d, f"{slug}.py"), os.path.join(d, f"{slug}.json")
    if not os.path.isfile(code_path):
        return None
    try:
        with open(code_path, encoding="utf-8") as f:
            code = f.read()
        meta = {}
        if os.path.isfile(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
        return {"name": slug, "code": code, **meta}
    except Exception as exc:
        log.warning("Could not load script '%s': %s", slug, exc)
        return None


def _list_scripts(query: str | None = None) -> list[dict]:
    """Catalogue only — never the code. Deliberately cheap to call."""
    out = []
    d = _scripts_dir()
    try:
        for fn in os.listdir(d):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                continue
            if query:
                hay = f"{meta.get('name','')} {meta.get('description','')}".lower()
                if not all(t in hay for t in query.lower().split()):
                    continue
            meta.pop("code", None)
            # Trim what the agent reads. The catalogue is consulted on every run, so a
            # library of 12 full descriptions is already ~3KB of context per call and
            # grows without bound.
            desc = (meta.get("description") or "")
            out.append({
                "name": meta.get("name"),
                "description": desc[:160] + ("..." if len(desc) > 160 else ""),
                "runs": meta.get("runs"),
                "last_status": meta.get("last_status"),
                "last_rows": meta.get("last_rows"),
                "saved_at": meta.get("saved_at"),
                "execution_mode": meta.get("execution_mode") or "legacy_script",
                "timeout_seconds": meta.get("timeout_seconds") or SAVED_SCRIPT_TIMEOUT_SECONDS,
                "publication_status": meta.get("publication_status") or "legacy_unverified",
                "code_sha256": meta.get("code_sha256"),
            })
    except Exception as exc:
        log.warning("Could not list scripts: %s", exc)
    out.sort(key=lambda m: m.get("saved_at") or "", reverse=True)
    return out


def _install_bundled_scripts() -> None:
    """Install image-bundled saved scripts into the persistent runtime library."""
    bundled_dir = os.path.join(os.path.dirname(__file__), "seed_scripts")
    if not os.path.isdir(bundled_dir):
        return
    descriptions = {
        "api_discovery": (
            "Run this FIRST on any unfamiliar site. Decides the whole approach: is the "
            "data in the HTML (parse it, skip the browser) or does it arrive by XHR (the "
            "API is the target and the DOM is a decoy)? Captures every JSON call with full "
            "bodies and ranks the endpoints a harvester would replay. Not site-specific."
        ),
        "ats_job_harvest": (
            "Harvest public job postings from company ATS boards (Greenhouse, Lever, Ashby, "
            "SmartRecruiters, Recruitee, Workable) into one normalized schema as JSON + CSV, "
            "with a nonsense-slug negative control so non-existent companies surface as "
            "visible gaps rather than silent zeros. Public postings only."
        ),
        "nse_index_financials": (
            "Harvest full company financials for any NSE index (nifty50/100/200/500) from "
            "screener.in — P&L, balance sheet, cash flow, ratios, quarterly, shareholding "
            "and CAGR tables — using NSE's published constituent CSV. Resumable: fetches "
            "only missing symbols, then writes flat JSON + deep JSON + CSV."
        ),
    }
    destination = _scripts_dir()
    for name, description in descriptions.items():
        source_path = os.path.join(bundled_dir, f"{name}.py")
        if not os.path.isfile(source_path):
            continue
        try:
            with open(source_path, encoding="utf-8") as handle:
                code = handle.read()
            code_path = os.path.join(destination, f"{name}.py")
            meta_path = os.path.join(destination, f"{name}.json")
            previous = {}
            if os.path.isfile(meta_path):
                with open(meta_path, encoding="utf-8") as handle:
                    previous = json.load(handle)
            with open(code_path, "w", encoding="utf-8") as handle:
                handle.write(code)
            meta = {
                **previous,
                "name": name,
                "description": description,
                "engine": "camoufox",
                "saved_at": previous.get("saved_at") or datetime.now().isoformat(),
                "runs": int(previous.get("runs") or 0),
                "last_status": previous.get("last_status") or "bundled",
                "code_chars": len(code),
                "bundled": True,
                "execution_mode": "complete_saved_workflow",
                "timeout_seconds": SAVED_SCRIPT_TIMEOUT_SECONDS,
            }
            with open(meta_path, "w", encoding="utf-8") as handle:
                json.dump(_json_safe(meta), handle, ensure_ascii=False, indent=2)
            log.info("Installed bundled script '%s' (%d chars).", name, len(code))
        except Exception as exc:
            log.warning("Could not install bundled script '%s': %s", name, exc)


_PY_EATEN_ESCAPES = ("\\n", "\\t", "\\r", "\\f", "\\v", "\\b", "\\a")


def _check_js_escaping(code: str) -> list[str]:
    """Warn when embedded JS sits in a NON-raw Python string.

    Real failure, 49 URLs out of 49:

        rec = page.evaluate('''() => {                  <- not raw
          ...innerText.split(/\\n+/)                    <- Python eats the \\n

    Python turns \\n into an actual newline, so the browser receives a regex literal
    broken across two lines and throws "unterminated regular expression literal". The
    sibling /\\s+/g on the line above is harmless, because \\s is not a Python escape —
    which is exactly why this is so easy to misdiagnose.

    Any of \\n \\t \\r \\f \\v \\b \\a inside a non-raw triple-quoted block is a bug: JS
    wanting those writes them itself, and Python consuming them corrupts the source.
    """
    warnings = []
    for quote in ('"""', "'''"):
        pos = 0
        while True:
            start = code.find(quote, pos)
            if start == -1:
                break
            end = code.find(quote, start + 3)
            if end == -1:
                break
            prefix = code[max(0, start - 2):start]
            is_raw = prefix.rstrip('"\'').lower().endswith("r")
            block = code[start + 3:end]
            if not is_raw:
                found = sorted({e for e in _PY_EATEN_ESCAPES if e in block})
                if found:
                    line = code.count("\n", 0, start) + 1
                    warnings.append(
                        f"line {line}: non-raw {quote} block contains "
                        f"{', '.join(repr(f) for f in found)} — Python will convert these "
                        f"before the browser sees them, which breaks JS regex and string "
                        f"literals. Prefix the block with r: r{quote}...{quote}"
                    )
            pos = end + 3
    return warnings


def _looks_like_total_failure(output) -> str | None:
    """Did the script produce nothing at all? Returns a reason, or None.

    A script that exits 0 having failed every single unit is not a success, and must
    not be recorded as one. This exact case reported status "success", was saved to the
    library as a working harvest, and handed the user an empty dataset with a confident
    summary attached.
    """
    if not isinstance(output, dict):
        return None
    fail_keys = ("failures", "failed", "failed_this_run", "errors", "error_count")
    ok_keys = ("records", "ok", "rows", "succeeded", "companies", "count",
               "total_now", "usable_rows", "saved", "fetched_this_run", "items")

    def as_count(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, (list, tuple, dict)):
            return len(v)
        return None

    fails = [as_count(output[k]) for k in fail_keys if k in output]
    oks = [as_count(output[k]) for k in ok_keys if k in output]
    fails = [n for n in fails if n is not None]
    oks = [n for n in oks if n is not None]
    if not fails or max(fails) <= 0:
        return None
    if oks and max(oks) > 0:
        return None                    # partial success is still success
    return (f"every unit failed: {max(fails)} failure(s) and no output "
            f"({', '.join(f'{k}={output[k]!r}' for k in list(fail_keys) + list(ok_keys) if k in output)})")


def _files_written_since(since: float, limit: int = 40) -> list[dict]:
    """Files under the dataset root touched since `since`, newest first.

    A killed script leaves its output on disk with no way to name it, so scan for what
    changed while it was running and hand back fetchable paths.
    """
    root = _sessions_root()
    found = []
    try:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if st.st_mtime >= since - 5:
                    rel = os.path.relpath(full, root).replace(os.sep, "/")
                    found.append({
                        "path": full,
                        "fetch": f"/files/{rel}",
                        "bytes": st.st_size,
                        "lines": _count_lines(full) if name.endswith(".jsonl") else None,
                    })
    except Exception as exc:
        log.warning("Could not scan for salvaged files: %s", exc)
    found.sort(key=lambda f: -f["bytes"])
    return found[:limit]


def _count_lines(path: str) -> int | None:
    try:
        with open(path, "rb") as f:
            return sum(1 for _ in f)
    except Exception:
        return None


# Set on the thread of an HTTP-triggered saved-script run (POST /scripts/<name>/run).
# The caps below protect an agent's context; an HTTP caller has none, and a capped
# result silently loses rows.
_uncapped = threading.local()
# Set by HTTP saved-script runs, which already run on their own background thread:
# run the script inline with its full budget instead of the 25s foreground window
# plus an offloaded inner job.
_direct_run = threading.local()


def _caps_disabled() -> bool:
    return getattr(_uncapped, "on", False)


def _cap_result(value, limit: int, mine: bool = False, _depth: int = 0):
    """Trim a tool result to what the agent can afford to carry.

    Two rules, deliberately simple:
      * any string over `limit` is truncated
      * any list over MCP_MAX_RESULT_ITEMS is truncated

    Both leave a marker naming what was dropped and where the full version lives,
    so the agent reads from disk instead of re-scraping.
    """
    if limit <= 0 or _depth > 8:
        return value
    if isinstance(value, str) and len(value) > limit:
        if mine:
            note = (f"\n\n[MINE MODE — {len(value)} chars withheld, {limit} shown. Content is "
                    f"NOT returned during a mining run; it is already saved to this run's "
                    f"dataset on disk. Parse it inside run_custom_playwright_script and "
                    f"mcp_save() a summary. Do not re-scrape to see more.]")
        else:
            note = (f"\n\n[TRUNCATED — {len(value)} chars total, {limit} shown. The full text "
                    f"is saved in this run's dataset on disk. Do NOT re-scrape to see more: "
                    f"for bulk work write a script that parses server-side and returns only "
                    f"a summary.]")
        return value[:limit] + note
    if isinstance(value, dict):
        return {k: _cap_result(v, limit, mine, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        capped = [_cap_result(v, limit, mine, _depth + 1) for v in value[:MCP_MAX_RESULT_ITEMS]]
        if len(value) > MCP_MAX_RESULT_ITEMS:
            capped.append(
                f"[TRUNCATED — {len(value)} items total, {MCP_MAX_RESULT_ITEMS} shown. "
                f"The rest are on disk in the session dataset.]")
        return capped
    return value


def _as_items(result) -> list:
    """Normalise an arbitrary tool return value into a JSON-safe items list."""
    safe = _json_safe(result)
    return safe if isinstance(safe, list) else [safe]


def _job_path(job_id: str) -> str:
    return os.path.join(JOBS_DIR, f"{job_id}.json")


def _persist_job(job: dict) -> None:
    """Write a job to disk atomically. Persistence failure must never break scraping."""
    try:
        os.makedirs(JOBS_DIR, exist_ok=True)
        target = _job_path(job["id"])
        tmp = f"{target}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_json_safe(job), f, ensure_ascii=False)
        os.replace(tmp, target)
    except Exception as exc:
        log.warning("Could not persist job %s: %s", job.get("id"), exc)


def _delete_persisted_job(job_id: str) -> None:
    try:
        path = _job_path(job_id)
        if os.path.exists(path):
            os.remove(path)
    except Exception as exc:
        log.warning("Could not delete persisted job %s: %s", job_id, exc)


def _evict_old_jobs_locked() -> None:
    """Bound the job store. Assumes _jobs_lock is held."""
    if len(_jobs_db) <= MAX_STORED_JOBS:
        return
    # A long saved workflow may legitimately run for hours. Evicting it merely
    # because it is old makes the poll endpoint forget live work while the subprocess
    # keeps scraping. Remove terminal jobs first and never evict processing work.
    terminal = sorted(
        (
            item
            for item in _jobs_db.items()
            if item[1].get("status") != "processing"
        ),
        key=lambda kv: kv[1].get("created_at", ""),
    )
    overflow = len(_jobs_db) - MAX_STORED_JOBS
    for job_id, _ in terminal[:overflow]:
        _jobs_db.pop(job_id, None)
        _delete_persisted_job(job_id)
        log.info("Evicted job %s (store exceeded %d entries).", job_id, MAX_STORED_JOBS)


def _register_job(job: dict) -> None:
    with _jobs_lock:
        _jobs_db[job["id"]] = job
        _evict_old_jobs_locked()
        _persist_job(job)


def _load_persisted_jobs() -> None:
    """Restore jobs from disk on startup, dropping expired ones.

    Any job still marked 'processing' belonged to a process that no longer exists,
    so its worker thread is gone. It is re-labelled 'interrupted' rather than left
    to look like it is still making progress.
    """
    if not os.path.isdir(JOBS_DIR):
        return
    restored = interrupted = 0
    cutoff = datetime.now() - timedelta(seconds=JOB_TTL_SECONDS)
    for name in os.listdir(JOBS_DIR):
        if not name.endswith(".json"):
            continue
        path = os.path.join(JOBS_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                job = json.load(f)
            if not isinstance(job, dict) or "id" not in job:
                os.remove(path)
                continue
            try:
                if datetime.fromisoformat(job.get("created_at", "")) < cutoff:
                    os.remove(path)
                    continue
            except (TypeError, ValueError):
                pass  # Unparseable timestamp — keep the job rather than lose data.
            if job.get("status") == "processing":
                job["status"] = "interrupted"
                job["error"] = "Server restarted before this job finished. Resubmit it."
                interrupted += 1
            _jobs_db[job["id"]] = job
            restored += 1
        except Exception as exc:
            log.warning("Could not restore job file %s: %s", name, exc)
    if restored:
        log.info("Restored %d job(s) from %s (%d marked interrupted).",
                 restored, JOBS_DIR, interrupted)


# ═══════════════════════════════════════════════════════════════════════════
# RESEARCH SESSION LEDGER
# ═══════════════════════════════════════════════════════════════════════════

_SESSIONS_ROOT_RESOLVED: str | None = None


def _sessions_root() -> str:
    """Resolve (once) a writable directory for datasets.

    If SESSIONS_ROOT is not writable — the usual cause being that the host
    directory was never bind-mounted into the container — fall back to /tmp and
    say so LOUDLY. Silently discarding a research dataset is the worst possible
    failure for this feature.
    """
    global _SESSIONS_ROOT_RESOLVED
    if _SESSIONS_ROOT_RESOLVED is not None:
        return _SESSIONS_ROOT_RESOLVED

    for candidate, is_fallback in ((SESSIONS_ROOT, False), ("/tmp/mcp_datasets", True)):
        try:
            os.makedirs(candidate, exist_ok=True)
            probe = os.path.join(candidate, ".write_probe")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            if is_fallback:
                log.warning(
                    "SESSIONS DIR '%s' is not writable — falling back to '%s'. "
                    "Datasets will NOT survive a container rebuild. Bind-mount a host "
                    "directory to %s to keep them.",
                    SESSIONS_ROOT, candidate, SESSIONS_ROOT,
                )
            else:
                log.info("Research datasets will be written to %s", candidate)
                # On a PaaS the container filesystem is recreated on every deploy, so a
                # writable directory is not a durable one. This is where the SCRIPT
                # LIBRARY lives (<root>/scripts), which is the whole reuse-as-an-API
                # story — losing it on each push would quietly undo that, and the
                # symptom (an empty /scripts after a deploy) looks like a bug rather
                # than a missing volume.
                if IS_PUBLIC_DEPLOYMENT:
                    mounted = False
                    try:
                        with open("/proc/mounts", encoding="utf-8") as _mf:
                            points = [ln.split()[1] for ln in _mf if len(ln.split()) > 1]
                        real = os.path.realpath(candidate)
                        mounted = any(real == p or real.startswith(p.rstrip("/") + "/")
                                      for p in points if p not in ("/", ""))
                    except Exception:
                        pass
                    if not mounted:
                        log.warning(
                            "EPHEMERAL STORAGE: %s is writable but is NOT a mounted "
                            "volume. On a hosted deploy the container filesystem is "
                            "rebuilt on every push, so saved scripts (%s/scripts), "
                            "datasets and job history will be LOST on each deploy. "
                            "Attach a persistent volume mounted at %s, or set "
                            "MCP_SESSIONS_DIR to one.",
                            candidate, candidate, candidate,
                        )
                    else:
                        log.info("Datasets directory is on a mounted volume — durable "
                                 "across deploys.")
            _SESSIONS_ROOT_RESOLVED = candidate
            return candidate
        except Exception as exc:
            log.warning("Sessions dir '%s' unusable: %s", candidate, exc)

    _SESSIONS_ROOT_RESOLVED = "/tmp"
    log.error("No writable dataset directory found. Falling back to /tmp.")
    return _SESSIONS_ROOT_RESOLVED


_install_bundled_scripts()


def _session_dir(session_id: str) -> str:
    return os.path.join(_sessions_root(), session_id)


def _pages_jsonl_path(session_id: str) -> str:
    return os.path.join(_session_dir(session_id), "pages.jsonl")


def _dataset_path(session_id: str) -> str:
    return os.path.join(_session_dir(session_id), "dataset.json")


def _new_session_locked(user_prompt: str | None = None, label: str | None = None,
                        mode: str = "research") -> dict:
    """Mint a session. Assumes _sessions_lock is held."""
    global _active_session_id
    session_id = f"sess_{uuid.uuid4().hex[:16]}"
    now = datetime.now().isoformat()
    session = {
        "session_id": session_id,
        "label": label,
        "mode": mode if mode in ("mine", "research") else "research",
        "user_prompt": user_prompt,
        "intents": [],
        "status": "active",
        "created_at": now,
        "last_activity_at": now,
        "sealed_at": None,
        "seal_reason": None,
        # Only METADATA lives in memory. Page markdown streams straight to the
        # JSONL on disk, so a 40-site run costs kilobytes of RAM, not megabytes.
        "pages_index": {},
        "tool_calls": [],
        "errors": [],
        "duplicates_skipped": 0,
        "pages_dropped": 0,
    }
    try:
        os.makedirs(_session_dir(session_id), exist_ok=True)
    except Exception as exc:
        log.warning("Could not create session dir for %s: %s", session_id, exc)
    _sessions[session_id] = session
    _active_session_id = session_id
    log.info("Research session %s opened.", session_id)
    return session


def _resolve_session_locked(session_id: str | None = None, create: bool = True) -> dict | None:
    """Find the session a tool call belongs to. Assumes _sessions_lock is held.

    Resolution is by IDLE WINDOW, not by MCP transport id, deliberately: n8n may
    open a fresh transport per tool call, which would shatter one research run
    into forty single-page sessions. An idle window keeps a whole run together
    regardless of transport behaviour.

    Trade-off: this assumes one research run at a time. Two agents scraping
    concurrently would braid into one dataset — acceptable for a single-operator
    setup, and an explicit session_id always overrides.
    """
    if session_id:
        return _sessions.get(session_id)

    if _active_session_id:
        current = _sessions.get(_active_session_id)
        if current and current["status"] == "active":
            try:
                idle = (datetime.now() - datetime.fromisoformat(current["last_activity_at"])).total_seconds()
            except (TypeError, ValueError):
                idle = 0
            if idle <= SESSION_IDLE_SECONDS:
                return current
            # Gone stale — seal it so its data lands, then start fresh below.
            _seal_session_locked(current["session_id"], reason="idle_timeout")

    return _new_session_locked() if create else None


def _write_session_meta_locked(session: dict) -> None:
    """Checkpoint session metadata (small, no page bodies)."""
    try:
        meta = {k: v for k, v in session.items() if k != "pages_index"}
        meta["page_count"] = len(session["pages_index"])
        meta["urls"] = list(session["pages_index"].keys())
        path = os.path.join(_session_dir(session["session_id"]), "meta.json")
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_json_safe(meta), f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as exc:
        log.warning("Could not checkpoint session %s: %s", session.get("session_id"), exc)


def _append_page_locked(session: dict, page: dict) -> bool:
    """Append one page to the session's JSONL. Assumes _sessions_lock is held.

    Appending line-by-line (rather than rewriting a growing JSON blob on every
    page) keeps this O(1) per page and crash-safe: a container kill mid-run loses
    at most the page in flight.
    """
    url = page.get("url")
    if not url:
        return False
    if url in session["pages_index"]:
        session["duplicates_skipped"] += 1
        return False
    if len(session["pages_index"]) >= MAX_SESSION_PAGES:
        session["pages_dropped"] += 1
        return False

    body = page.get("markdown") or page.get("content") or ""
    if isinstance(body, str) and len(body) > MAX_PAGE_CHARS:
        body = body[:MAX_PAGE_CHARS]
        page = dict(page, truncated=True)

    record = {
        "url": url,
        "title": page.get("title"),
        "markdown": body,
        "word_count": page.get("word_count", len(body.split()) if body else 0),
        "fetcher": page.get("fetcher"),
        "status_code": page.get("status_code"),
        "has_tables": page.get("has_tables"),
        "items": page.get("items"),
        "failover_engine": page.get("failover_engine"),
        "truncated": page.get("truncated", False),
        "scraped_at": datetime.now().isoformat(),
        "tool": page.get("_tool"),
    }
    try:
        with open(_pages_jsonl_path(session["session_id"]), "a", encoding="utf-8") as f:
            f.write(json.dumps(_json_safe(record), ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("Could not append page %s to session %s: %s", url, session["session_id"], exc)
        return False

    session["pages_index"][url] = {
        "title": record["title"],
        "word_count": record["word_count"],
        "fetcher": record["fetcher"],
        "status_code": record["status_code"],
        "scraped_at": record["scraped_at"],
        "tool": record["tool"],
    }
    return True


# Tools whose results are bookkeeping, not research data.
_SESSION_SKIP_TOOLS = {
    "start_research_session",
    "finalize_research_session",
    "research_session_status",
    "check_scrape_job",
    "start_bulk_scrape_job",
    "close_browser_session",
    "screenshot",  # returns binary; nothing textual to reconcile
}


def _extract_pages(tool_name: str, result) -> list[dict]:
    """Pull page-shaped records out of any tool result."""
    if not isinstance(result, dict):
        return []
    # A job descriptor or an error, not content.
    if "job_id" in result or result.get("status") in ("failed", "rejected"):
        return []

    pages = []
    if isinstance(result.get("results"), list):        # batch_scrape / crawl_site
        for r in result["results"]:
            if isinstance(r, dict) and r.get("url") and "error" not in r:
                pages.append(dict(r, _tool=tool_name))
    elif result.get("url"):                            # single-page tools
        if result.get("markdown") or result.get("content") or result.get("items"):
            pages.append(dict(result, _tool=tool_name))
    return pages


def _record_in_session(tool_name: str, result, session_id: str | None = None) -> None:
    """Fold a tool result into the active research session. Never raises."""
    if tool_name in _SESSION_SKIP_TOOLS:
        return
    try:
        with _sessions_lock:
            session = _resolve_session_locked(session_id)
            if session is None or session["status"] != "active":
                return

            pages = _extract_pages(tool_name, result)
            added = sum(1 for p in pages if _append_page_locked(session, p))

            entry = {
                "tool": tool_name,
                "at": datetime.now().isoformat(),
                "pages_added": added,
            }
            if isinstance(result, dict):
                entry["url"] = result.get("url")
                if result.get("error"):
                    entry["error"] = str(result["error"])[:500]
                    session["errors"].append({
                        "tool": tool_name,
                        "url": result.get("url"),
                        "error": entry["error"],
                        "at": entry["at"],
                    })
                for err in (result.get("errors") or []):
                    if isinstance(err, dict):
                        session["errors"].append({"tool": tool_name, **_json_safe(err)})
            session["tool_calls"].append(entry)
            session["last_activity_at"] = entry["at"]
            _write_session_meta_locked(session)
    except Exception as exc:
        # Capture must never break a scrape.
        log.warning("Session capture failed for tool '%s': %s", tool_name, exc)


def _seal_session_locked(session_id: str, reason: str = "explicit") -> dict:
    """Consolidate a session into one dataset.json. Assumes _sessions_lock is held."""
    global _active_session_id
    session = _sessions.get(session_id)
    if session is None:
        return {"error": f"Session '{session_id}' not found.", "status": "not_found"}
    if session["status"] == "sealed":
        return {
            "session_id": session_id,
            "status": "already_sealed",
            "dataset_path": _dataset_path(session_id),
            "pages": len(session["pages_index"]),
        }

    # Read the page bodies back off disk rather than holding them in memory.
    pages: list[dict] = []
    jsonl = _pages_jsonl_path(session_id)
    if os.path.exists(jsonl):
        try:
            with open(jsonl, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        pages.append(json.loads(line))
                    except json.JSONDecodeError:
                        session["pages_dropped"] += 1
        except Exception as exc:
            log.error("Could not read pages for session %s: %s", session_id, exc)

    sealed_at = datetime.now().isoformat()
    total_words = sum(p.get("word_count") or 0 for p in pages)

    bundle = {
        "session_id": session_id,
        "label": session.get("label"),
        "mode": session.get("mode") or "research",
        "user_prompt": session.get("user_prompt"),
        "intents": session.get("intents", []),
        "created_at": session.get("created_at"),
        "sealed_at": sealed_at,
        "seal_reason": reason,
        "totals": {
            "pages": len(pages),
            "words": total_words,
            "tool_calls": len(session.get("tool_calls", [])),
            "duplicates_skipped": session.get("duplicates_skipped", 0),
            "pages_dropped": session.get("pages_dropped", 0),
            "errors": len(session.get("errors", [])),
        },
        "urls": [p.get("url") for p in pages],
        "tool_calls": session.get("tool_calls", []),
        "errors": session.get("errors", []),
        "pages": pages,
    }

    dataset_path = _dataset_path(session_id)
    written = False
    try:
        tmp = f"{dataset_path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_json_safe(bundle), f, ensure_ascii=False, indent=2)
        os.replace(tmp, dataset_path)
        written = True
    except Exception as exc:
        log.error("Could not write dataset for session %s: %s", session_id, exc)

    session["status"] = "sealed"
    session["sealed_at"] = sealed_at
    session["seal_reason"] = reason
    _write_session_meta_locked(session)

    if _active_session_id == session_id:
        _active_session_id = None

    size = os.path.getsize(dataset_path) if written and os.path.exists(dataset_path) else 0
    log.info("Research session %s sealed (%s): %d pages, %d words, %.1f KB -> %s",
             session_id, reason, len(pages), total_words, size / 1024, dataset_path)

    # Small acknowledgement — the payload stays on disk, out of the agent's context.
    return {
        "session_id": session_id,
        "status": "sealed" if written else "seal_failed",
        "seal_reason": reason,
        "user_prompt": session.get("user_prompt"),
        "dataset_path": dataset_path,
        "dataset_bytes": size,
        "totals": bundle["totals"],
    }


def _session_reaper() -> None:
    """Seal sessions that have gone quiet, so data lands without an explicit call."""
    while True:
        time.sleep(SESSION_REAP_INTERVAL_SECONDS)
        try:
            now = datetime.now()
            with _sessions_lock:
                stale = []
                for sid, s in _sessions.items():
                    if s["status"] != "active":
                        continue
                    try:
                        idle = (now - datetime.fromisoformat(s["last_activity_at"])).total_seconds()
                    except (TypeError, ValueError):
                        continue
                    if idle > SESSION_IDLE_SECONDS:
                        stale.append(sid)
                for sid in stale:
                    _seal_session_locked(sid, reason="idle_timeout")
        except Exception as exc:
            log.warning("Session reaper error: %s", exc)


# ═══════════════════════════════════════════════════════════════════════════
# FOREGROUND TIMEOUT / BACKGROUND OFFLOAD
# ═══════════════════════════════════════════════════════════════════════════

def _run_with_timeout(
    tool_name: str,
    func,
    *args,
    pool: ThreadPoolExecutor | None = None,
    background_timeout_seconds: int | None = None,
    **kwargs,
):
    """Run `func` under the hard foreground ceiling.

    Three distinct outcomes, which the previous implementation conflated:
      * completes in time            → the real result
      * raises                       → a structured error dict (NOT a fake job)
      * exceeds MCP_TOOL_TIMEOUT_SECONDS → a job_id; work continues in background

    The old version wrapped `future.result(timeout=...)` in a bare `except Exception`,
    so a ValueError from a bad URL produced a bogus job_id and the caller had to poll
    a job just to discover the tool had failed instantly.
    """
    global _active_tools

    target_pool = pool or _tool_timeout_pool
    gated = pool is None  # Only the shared foreground pool is admission-controlled.

    if gated:
        with _active_tools_lock:
            if _active_tools >= MCP_MAX_CONCURRENT_TOOLS:
                log.warning("Rejected '%s': %d tools already in flight.", tool_name, _active_tools)
                return {
                    "status": "rejected",
                    "error": "server_saturated",
                    "tool": tool_name,
                    "message": f"All {MCP_MAX_CONCURRENT_TOOLS} worker slots are busy. Retry shortly.",
                }
            _active_tools += 1

    def _release(_f=None):
        global _active_tools
        with _active_tools_lock:
            _active_tools = max(0, _active_tools - 1)

    try:
        future = target_pool.submit(func, *args, **kwargs)
    except Exception as exc:
        if gated:
            _release()
        log.exception("Could not schedule tool '%s'.", tool_name)
        return {"status": "failed", "error": str(exc), "error_type": type(exc).__name__, "tool": tool_name}

    if gated:
        future.add_done_callback(_release)

    try:
        result = future.result(timeout=MCP_TOOL_TIMEOUT_SECONDS)
        # Capture FIRST so the dataset keeps the full text, then cap the agent's copy.
        _record_in_session(tool_name, result)
        if _caps_disabled():
            return result
        mine = _session_mode() == "mine" and tool_name not in _CURATED_TOOLS
        return _cap_result(result, _result_limit(tool_name), mine=mine)
    except FuturesTimeoutError:
        pass  # Genuine timeout — fall through to offload.
    except Exception as exc:
        log.exception("Tool '%s' failed.", tool_name)
        failure = {
            "status": "failed",
            "error": str(exc),
            "error_type": type(exc).__name__,
            "tool": tool_name,
        }
        _record_in_session(tool_name, failure)
        return failure

    # Bind the session NOW, while it is still active. If we waited until the
    # background finished, a long job could land in a later session — or open a
    # brand new one after the reaper sealed this one.
    with _sessions_lock:
        _bound = _resolve_session_locked()
        bound_session_id = _bound["session_id"] if _bound else None

    job_id = f"job_{uuid.uuid4().hex[:12]}"
    _register_job({
        "id": job_id,
        "status": "processing",
        "kind": "offloaded_tool",
        "total_urls": 1,
        "processed_count": 0,
        "total_items_extracted": 0,
        "urls": [],
        "item_selector": None,
        "fields": {},
        "fetcher": tool_name,
        "proxies": [],
        "cookies": None,
        "created_at": datetime.now().isoformat(),
        "items": [],
        "failed": [],
    })

    background_ceiling = int(
        background_timeout_seconds or MCP_BACKGROUND_TIMEOUT_SECONDS
    )

    def _background_finish():
        try:
            raw_result = future.result(timeout=background_ceiling)
            _record_in_session(tool_name, raw_result, session_id=bound_session_id)
            items, status, failed = _as_items(raw_result), "completed", []
        except FuturesTimeoutError:
            items, status = [], "failed"
            failed = [{"error": f"Exceeded background ceiling of {background_ceiling}s."}]
            log.error("Offloaded tool '%s' (job %s) exceeded the background ceiling.", tool_name, job_id)
        except Exception as exc:
            items, status = [], "failed"
            failed = [{"error": str(exc), "error_type": type(exc).__name__}]
            log.exception("Offloaded tool '%s' (job %s) failed.", tool_name, job_id)

        with _jobs_lock:
            job = _jobs_db.get(job_id)
            if job is None:
                return  # Evicted while running.
            job["status"] = status
            job["items"] = items
            job["failed"] = failed
            job["total_items_extracted"] = len(items)
            job["processed_count"] = 1
            job["completed_at"] = datetime.now().isoformat()
            _persist_job(job)

    _offload_finish_pool.submit(_background_finish)

    log.warning("Tool '%s' exceeded %ds. Offloaded to background job '%s'.",
                tool_name, MCP_TOOL_TIMEOUT_SECONDS, job_id)
    return {
        "job_id": job_id,
        "status": "processing",
        "message": f"Tool '{tool_name}' exceeded the {MCP_TOOL_TIMEOUT_SECONDS}s foreground limit. "
                   f"Work continues in background job '{job_id}'. "
                   f"Call check_scrape_job('{job_id}') to retrieve the results.",
    }


# ═══════════════════════════════════════════════════════════════════════════
# HELPERS & PROXY MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════

def _validate_url(url: str) -> str:
    """Validate and normalise a URL."""
    url = (url or "").strip()
    if not url:
        raise ValueError("URL cannot be empty.")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.hostname:
        raise ValueError(f"Invalid URL: {url}")
    return url


def _get_html(res) -> str:
    """Extract HTML string from a Scrapling response object.

    Scrapling's .text property returns an empty string; the real HTML lives in
    .body (bytes). NEVER read res.text directly anywhere in this file.
    """
    if hasattr(res, "body") and res.body:
        body = res.body
        if isinstance(body, bytes):
            return body.decode("utf-8", errors="ignore")
        return str(body)
    if hasattr(res, "html_content") and res.html_content:
        return str(res.html_content)
    if hasattr(res, "text") and res.text:
        return str(res.text)
    return str(res)


def _get_proxy_pool(custom_proxies: list[str] | None = None) -> list[str]:
    """Get list of proxies from explicit argument or PROXY_POOL env var."""
    if custom_proxies:
        return [p.strip() for p in custom_proxies if p.strip()]
    env_pool = os.environ.get("PROXY_POOL", "").strip()
    if env_pool:
        return [p.strip() for p in env_pool.split(",") if p.strip()]
    return []


def _egress_proxy() -> str | None:
    """The always-on egress proxy, if entrypoint.sh brought Tailscale up.

    Unlike PROXY_POOL, which is only tried after a direct request is refused, this
    carries EVERY request: sites like GeM refuse the datacenter's foreign IP outright,
    so there is no useful direct attempt to make first.
    """
    return os.environ.get("SCRAPA_EGRESS_PROXY", "").strip() or None


def _pw_proxy() -> dict | None:
    """_egress_proxy() in the shape Playwright and Camoufox launch() expect."""
    p = _egress_proxy()
    return {"server": p} if p else None


def _parse_cookies(cookies_input) -> dict | None:
    """Parse cookies from dict, "key=val; key2=val2" string, or None."""
    if cookies_input is None:
        return None
    if isinstance(cookies_input, dict):
        return cookies_input
    if isinstance(cookies_input, str):
        cookies = {}
        for pair in cookies_input.split(";"):
            pair = pair.strip()
            if "=" in pair:
                key, value = pair.split("=", 1)
                cookies[key.strip()] = value.strip()
        return cookies if cookies else None
    return None


def _cookie_domain(url: str) -> str:
    """Derive a Playwright cookie domain from a URL.

    The previous implementation used hostname.lstrip("w.") to drop a "www."
    prefix. str.lstrip strips a CHARACTER SET, not a prefix, so it silently
    mangled any host beginning with 'w' or '.': weather.com -> eather.com,
    web.site.com -> eb.site.com. Cookies then failed to apply at all.
    """
    host = (urlparse(url).hostname or "").strip().lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    # Playwright rejects a leading dot on hosts that are not real domains
    # (IP literals, "localhost"), so only dot-prefix genuine dotted names.
    if re.fullmatch(r"[\d.]+", host) or ":" in host or "." not in host:
        return host
    return "." + host


def _format_playwright_cookies(cookies_dict: dict | None, url: str) -> list[dict] | None:
    """Format dictionary of cookies into Playwright cookie objects."""
    if not cookies_dict:
        return None
    domain = _cookie_domain(url)
    if not domain:
        return None

    playwright_cookies = []
    for name, value in cookies_dict.items():
        playwright_cookies.append({
            "name": str(name),
            "value": str(value).strip('"'),
            "domain": domain,
            "path": "/",
        })
    return playwright_cookies


def _empty_markdown_result() -> dict:
    return {
        "title": "", "markdown": "", "content": "",
        "word_count": 0, "has_tables": False, "table_count": 0,
    }


def _clean_html(
    raw_html: str,
    css_selector: str | None = None,
    include_links: bool = False,
) -> dict:
    """Parse HTML with lxml, strip boilerplate, extract clean text."""
    if isinstance(raw_html, bytes):
        raw_html = raw_html.decode("utf-8", errors="replace")

    # lxml raises ParserError on empty input — guard rather than crash the tool.
    if not raw_html or not raw_html.strip():
        result = {"title": "", "content": "", "word_count": 0}
        if include_links:
            result["links"] = []
        return result

    doc = lxml_html.fromstring(raw_html)

    for tag in BOILERPLATE_TAGS:
        for el in doc.cssselect(tag):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

    title_els = doc.cssselect("title")
    title = title_els[0].text_content().strip() if title_els else ""

    if css_selector:
        targets = doc.cssselect(css_selector)
        if not targets:
            raise ValueError(
                f"CSS selector '{css_selector}' matched nothing on the page."
            )
        text_parts = [el.text_content().strip() for el in targets]
        content = "\n\n".join(p for p in text_parts if p)
    else:
        body_els = doc.cssselect("body")
        root = body_els[0] if body_els else doc
        content = root.text_content()

    content = re.sub(r"\n{3,}", "\n\n", content)
    content = re.sub(r"[ \t]+", " ", content)
    content = content.strip()

    links = None
    if include_links:
        links = []
        for a in doc.cssselect("a[href]"):
            href = (a.get("href") or "").strip()
            link_text = (a.text_content() or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                links.append({"text": link_text, "href": href})

    word_count = len(content.split()) if content else 0
    result = {"title": title, "content": content, "word_count": word_count}
    if links is not None:
        result["links"] = links
    return result


def _html_to_markdown(
    raw_html: str,
    css_selector: str | None = None,
) -> dict:
    """Parse HTML, strip boilerplate, convert to clean Markdown."""
    if isinstance(raw_html, bytes):
        raw_html = raw_html.decode("utf-8", errors="replace")

    # lxml raises ParserError on empty input — guard rather than crash the tool.
    if not raw_html or not raw_html.strip():
        return _empty_markdown_result()

    if "RU=" in raw_html:
        def _fix_href(m):
            raw = m.group(1)
            raw = re.sub(r"/RK=.*$", "", raw)
            target = urllib.parse.unquote(raw)
            return f'href="{target}"'
        raw_html = re.sub(r'href="[^"]*RU=([^"]+)"', _fix_href, raw_html)

    doc = lxml_html.fromstring(raw_html)

    for tag in BOILERPLATE_TAGS:
        for el in doc.cssselect(tag):
            parent = el.getparent()
            if parent is not None:
                parent.remove(el)

    title_els = doc.cssselect("title")
    title = title_els[0].text_content().strip() if title_els else ""

    # Autonomous content inspection & extraction
    tables = doc.cssselect("table")
    has_tables = len(tables) > 0

    if css_selector:
        targets = doc.cssselect(css_selector)
        if targets:
            combined_html = "\n".join(
                lxml_tostring(el, encoding="unicode") for el in targets
            )
        else:
            log.warning("CSS selector '%s' matched nothing on page. Auto-detecting main content...", css_selector)
            main_els = doc.cssselect("main, article, #content, .content, .container, body")
            root = main_els[0] if main_els else doc
            combined_html = lxml_tostring(root, encoding="unicode")
    elif has_tables:
        body_els = doc.cssselect("body")
        root = body_els[0] if body_els else doc
        combined_html = lxml_tostring(root, encoding="unicode")
    else:
        main_els = doc.cssselect("main, article, #content, .content, body")
        root = main_els[0] if main_els else doc
        combined_html = lxml_tostring(root, encoding="unicode")

    markdown = md(
        combined_html,
        heading_style="ATX",
        strip=["img"],
        newline_style="backslash",
    )

    markdown = re.sub(r"\n{3,}", "\n\n", markdown)
    markdown = markdown.strip()

    serp_links = []
    for a in doc.cssselect("a[href]"):
        h = a.get("href", "")
        raw_unquoted = urllib.parse.unquote(h)
        target_url = None

        if "RU=" in h:
            m = re.search(r"RU=([^/&]+(?:/[^/&]+)*)", h)
            if m:
                unq = urllib.parse.unquote(m.group(1))
                target_url = re.sub(r"/RK=.*$", "", unq)
        elif "uddg=" in h:
            m = re.search(r"uddg=([^&]+)", h)
            if m:
                target_url = urllib.parse.unquote(m.group(1))
        elif "linkedin.com/in/" in raw_unquoted or "linkedin.com/company/" in raw_unquoted:
            target_url = raw_unquoted
        elif "/url?q=" in raw_unquoted:
            m = re.search(r"/url\?q=([^&]+)", raw_unquoted)
            if m:
                target_url = urllib.parse.unquote(m.group(1))

        if target_url and ("linkedin.com/in/" in target_url or "linkedin.com/company/" in target_url):
            if not any(ign in target_url for ign in ["search.yahoo.com", "images.search.yahoo.com", "video.search.yahoo.com", "google.com/search"]):
                text = a.text_content().strip() or target_url
                text = re.sub(r"\s+", " ", text).strip()
                serp_links.append(f"* [{text}]({target_url})")

    if serp_links:
        unique_links = list(dict.fromkeys(serp_links))
        markdown = "## Organic Search & Profile Links\n\n" + "\n".join(unique_links) + "\n\n" + markdown

    word_count = len(markdown.split()) if markdown else 0
    return {
        "title": title,
        "markdown": markdown,
        "content": markdown,
        "word_count": word_count,
        "has_tables": has_tables,
        "table_count": len(tables),
    }


def _apply_selector(doc, selector: str) -> list[str]:
    """Apply CSS selector with support for ::text and ::attr(name)."""
    selector = (selector or "").strip()
    if selector in (".", "self", ""):
        txt = doc.text_content().strip()
        return [txt] if txt else []
    if selector.startswith("::attr("):
        attr_name = selector[7:-1]
        val = (doc.get(attr_name) or "").strip()
        return [val] if val else []
    if selector == "::text":
        txt = doc.text_content().strip()
        return [txt] if txt else []

    if "::text" in selector:
        base = selector.replace("::text", "").strip()
        elements = doc.cssselect(base) if base else [doc]
        return [el.text_content().strip() for el in elements if el.text_content().strip()]
    elif "::attr(" in selector:
        match = re.match(r"(.*)::attr\((\w+)\)", selector)
        if match:
            base, attr_name = match.groups()
            elements = doc.cssselect(base.strip()) if base.strip() else [doc]
            return [(el.get(attr_name) or "").strip() for el in elements if (el.get(attr_name) or "").strip()]
        return []
    else:
        elements = doc.cssselect(selector)
        return [el.text_content().strip() for el in elements if el.text_content().strip()]


def _fetch_fast(url: str, cookies: dict | None = None, proxy: str | None = None, timeout: int = 10):
    """Fetch with Scrapling's fast HTTP Fetcher (curl_cffi).

    Direct connection by default; falls back through the proxy pool on block or
    refusal. The last response obtained is returned as a fallback rather than
    issuing yet another redundant request.
    """
    kwargs = dict(
        timeout=timeout,
        stealthy_headers=True,
        follow_redirects=True,
    )
    if cookies:
        kwargs["cookies"] = cookies
    proxy = proxy or _egress_proxy()
    if proxy:
        kwargs["proxy"] = proxy
        return Fetcher.get(url, **kwargs)

    last_res = None

    # 1. Direct connection by default
    try:
        res = Fetcher.get(url, **kwargs)
        last_res = res
        if res.status and res.status not in (429, 403, 503):
            return res
    except Exception as exc:
        log.warning("Direct fetch failed for %s (%s). Engaging Proxy Failover Pool...", url, exc)

    # 2. Try up to 3 proxy pool candidates on refusal/block (capped to protect the budget)
    for p_candidate in _get_proxy_pool()[:3]:
        try:
            log.info("Proxy Failover Attempt: %s for %s", p_candidate, url)
            p_kwargs = dict(kwargs)
            p_kwargs["proxy"] = p_candidate
            p_kwargs["timeout"] = 10
            res = Fetcher.get(url, **p_kwargs)
            last_res = res
            if res.status and res.status < 400:
                return res
        except Exception as p_exc:
            log.warning("Failover proxy %s failed for %s (%s). Trying next...", p_candidate, url, p_exc)

    if last_res is not None:
        return last_res
    return Fetcher.get(url, **kwargs)


def _fetch_stealth(
    url: str,
    cookies: dict | None = None,
    proxy: str | None = None,
    block_ads: bool = True,
    disable_resources: bool = True,
):
    """Fetch with StealthyFetcher (Camoufox anti-bot bypass).

    Direct by default, proxy pool failover on block. Capped at
    STEALTH_FETCH_TIMEOUT_SECONDS so a single fetch cannot consume the whole
    foreground tool budget.
    """
    proxy = proxy or _egress_proxy()

    def _do():
        kwargs = dict(
            headless=True,
            block_ads=block_ads,
            disable_resources=disable_resources,
        )
        pw_cookies = _format_playwright_cookies(cookies, url)
        if pw_cookies:
            kwargs["cookies"] = pw_cookies
        if proxy:
            kwargs["proxy"] = proxy
            return StealthyFetcher.fetch(url, **kwargs)

        last_res = None

        # 1. Direct connection by default
        try:
            res = StealthyFetcher.fetch(url, **kwargs)
            last_res = res
            if res.status and res.status not in (429, 403, 503):
                return res
        except Exception as exc:
            log.warning("Direct stealth fetch failed for %s (%s). Engaging Proxy Failover Pool...", url, exc)

        # 2. Try up to 2 proxy pool candidates on refusal/block
        for p_candidate in _get_proxy_pool()[:2]:
            try:
                log.info("Stealth Proxy Failover Attempt: %s for %s", p_candidate, url)
                p_kwargs = dict(kwargs)
                p_kwargs["proxy"] = p_candidate
                p_kwargs["timeout"] = 10
                res = StealthyFetcher.fetch(url, **p_kwargs)
                last_res = res
                if res.status and res.status < 400:
                    return res
            except Exception as p_exc:
                log.warning("Stealth failover proxy %s failed for %s (%s). Trying next...", p_candidate, url, p_exc)

        if last_res is not None:
            return last_res
        return StealthyFetcher.fetch(url, **kwargs)

    return _browser_pool.submit(_do).result(timeout=STEALTH_FETCH_TIMEOUT_SECONDS)


# ═══════════════════════════════════════════════════════════════════════════
# SEARCH ENGINE FAILOVER CASCADE
# ═══════════════════════════════════════════════════════════════════════════

def _is_search_url(url: str) -> bool:
    """Detect if a URL is a search engine results page."""
    search_domains = ["google.com/search", "google.co.", "bing.com/search",
                      "duckduckgo.com", "search.yahoo.com"]
    return any(d in url.lower() for d in search_domains)


# Phrases that identify a bot wall unambiguously. These fire regardless of page
# length, because a Cloudflare interstitial can carry a lot of markup.
_STRONG_BLOCK_SIGNALS = (
    "unusual traffic from your computer",
    "are not a robot",
    "please verify you are a human",
    "having trouble accessing google search",   # Google soft-redirect
    "before you continue to google",            # Google consent wall
    "enable javascript and cookies",            # JS-required wall
    "could not complete your request",          # DuckDuckGo error page
    "confirm this search was made by a human",  # DuckDuckGo duck bot wall
)

# Generic terms that also appear in legitimate articles, so they only count as a
# block signal on a page too short to be real content.
_WEAK_BLOCK_SIGNALS = (
    "captcha",
    "access denied",
    "security check",
    "ray id",           # Cloudflare
    "why did this happen",
    "oneclick",         # DuckDuckGo bot check
)

LONG_PAGE_WORD_THRESHOLD = 500


def _is_blocked(html: str) -> bool:
    """Detect a CAPTCHA / bot-block / redirect page rather than real content.

    Order matters. The previous version returned False for anything over 500
    tokens BEFORE testing any signal, so a long Cloudflare challenge page was
    declared clean and never escalated to stealth.
    """
    if not html or not html.strip():
        return True  # An empty response is always treated as blocked.
    lower = html.lower()
    if any(s in lower for s in _STRONG_BLOCK_SIGNALS):
        return True
    if len(lower.split()) > LONG_PAGE_WORD_THRESHOLD:
        return False  # Long page with no strong signal — real content.
    return any(s in lower for s in _WEAK_BLOCK_SIGNALS)


def _extract_query_from_url(url: str) -> str | None:
    """Extract the search query param from a search engine URL."""
    parsed = urlparse(url)
    params = urllib.parse.parse_qs(parsed.query)
    q = params.get("q") or params.get("p") or params.get("query")
    return q[0] if q else None


def _build_ddg_url(query: str) -> str:
    return f"https://html.duckduckgo.com/html/?q={urllib.parse.quote_plus(query)}"


def _build_yahoo_url(query: str) -> str:
    return f"https://search.yahoo.com/search?p={urllib.parse.quote_plus(query)}"


def _build_bing_url(query: str) -> str:
    return f"https://www.bing.com/search?q={urllib.parse.quote_plus(query)}"


# ---------------------------------------------------------------------------
# SERP circuit breaker
# ---------------------------------------------------------------------------
# Without this the cascade has no memory: it re-discovers that Google is blocked on
# every single request, forever, paying the full cost of two doomed tiers first.
#
# That cost is not theoretical. A Camoufox launch is 10-20s and each proxy attempt
# is up to 10s, so a search can burn past the 25s foreground ceiling, get offloaded
# to a background job, and hand the agent a job_id to poll instead of results —
# turning a 2-second DuckDuckGo answer into a multi-call round trip.
#
# After SERP_BREAKER_THRESHOLD consecutive failures an engine is skipped for
# SERP_BREAKER_COOLDOWN seconds, then probed again. Self-healing: add working
# proxies and Google comes back on its own without a redeploy.
SERP_BREAKER_THRESHOLD = int(os.environ.get("SERP_BREAKER_THRESHOLD", "3"))
SERP_BREAKER_COOLDOWN = int(os.environ.get("SERP_BREAKER_COOLDOWN_SECONDS", "600"))

_serp_health: dict[str, dict] = {}
_serp_health_lock = threading.Lock()
_serp_last_good: str | None = None


def _serp_breaker_open(engine: str) -> bool:
    """True if this engine is being skipped. Half-opens once the cooldown elapses."""
    with _serp_health_lock:
        h = _serp_health.get(engine)
        if not h or h.get("opened_at") is None:
            return False
        if time.monotonic() - h["opened_at"] >= SERP_BREAKER_COOLDOWN:
            h["opened_at"] = None
            h["fails"] = 0
            log.info("SERP breaker for '%s' cooled down — probing it again.", engine)
            return False
        return True


def _serp_record(engine: str, ok: bool) -> None:
    global _serp_last_good
    with _serp_health_lock:
        h = _serp_health.setdefault(engine, {"fails": 0, "opened_at": None})
        if ok:
            h["fails"] = 0
            h["opened_at"] = None
            _serp_last_good = engine
        else:
            h["fails"] += 1
            if h["fails"] >= SERP_BREAKER_THRESHOLD and h["opened_at"] is None:
                h["opened_at"] = time.monotonic()
                log.warning(
                    "SERP breaker OPEN for '%s' after %d consecutive failures. "
                    "Skipping it for %ds to stop paying for a doomed tier.",
                    engine, h["fails"], SERP_BREAKER_COOLDOWN,
                )


def _serp_reset_breakers() -> None:
    global _serp_last_good
    with _serp_health_lock:
        _serp_health.clear()
        _serp_last_good = None


def _serp_failover(url: str, cookies: dict | None = None, css_selector: str | None = None) -> dict:
    """
    5-tier search engine failover cascade:
      1. Fast HTTP fetch on original URL (Google)
      2. Stealth fetch on original URL (Camoufox anti-bot)
      3. DuckDuckGo HTML-only endpoint
      4. Yahoo Search
      5. Bing Search

    Each tier converts HTML to markdown and requires >= 30 words of VISIBLE
    content. Google often returns 90KB of JS boilerplate carrying only ~13 words
    of real text, so the gate MUST read the markdown word count, never the raw
    HTML length.
    """
    MIN_SERP_WORDS = 30
    query = _extract_query_from_url(url)

    def _try_tier(tier_num: int, tier_name: str, fetch_url: str, fetch_fn, engine: str | None = None):
        """Attempt a single tier. Returns (result_dict, success_bool)."""
        try:
            res = fetch_fn(fetch_url, cookies=cookies)
            raw = _get_html(res)
            if _is_blocked(raw):
                log.warning("Tier %d (%s) blocked for %s. Escalating...", tier_num, tier_name, fetch_url)
                return None, False
            result = _html_to_markdown(raw, css_selector=css_selector)
            md_words = result.get("word_count", 0)
            if md_words < MIN_SERP_WORDS:
                log.warning("Tier %d (%s) returned only %d words of visible content (min %d). Escalating...",
                            tier_num, tier_name, md_words, MIN_SERP_WORDS)
                return None, False
            result["url"] = fetch_url
            if engine:
                result["original_url"] = url
                result["failover_engine"] = engine
            result["status_code"] = getattr(res, "status", None)
            result["fetcher"] = "stealth" if "stealth" in tier_name else "fast"
            result["failover_tier"] = tier_num
            return result, True
        except Exception as exc:
            log.warning("Tier %d (%s) failed for %s: %s", tier_num, tier_name, fetch_url, exc)
            return None, False

    # (tier, name, fetch_url, fetch_fn, failover_engine, breaker_key)
    tiers = [
        (1, "fast", url, _fetch_fast, None, "google_fast"),
        (2, "stealth", url, _fetch_stealth, None, "google_stealth"),
    ]
    if query:
        tiers += [
            (3, "duckduckgo", _build_ddg_url(query), _fetch_fast, "duckduckgo", "duckduckgo"),
            (4, "yahoo", _build_yahoo_url(query), _fetch_fast, "yahoo", "yahoo"),
            (5, "bing", _build_bing_url(query), _fetch_fast, "bing", "bing"),
        ]

    open_keys = {t[5] for t in tiers if _serp_breaker_open(t[5])}
    runnable = [t for t in tiers if t[5] not in open_keys]

    if not runnable:
        # Everything is tripped. Never give up permanently — reset and try the lot.
        log.warning("Every SERP breaker is open. Resetting and retrying all tiers.")
        _serp_reset_breakers()
        open_keys, runnable = set(), list(tiers)

    # Try whatever worked last time first. This is where the latency win comes from:
    # once Google has tripped, a search goes straight to DuckDuckGo in one request
    # instead of paying for two doomed tiers to fail again.
    if _serp_last_good:
        runnable.sort(key=lambda t: 0 if t[5] == _serp_last_good else 1)

    if open_keys:
        log.info("Skipping tripped SERP tiers: %s", ", ".join(sorted(open_keys)))

    attempts = []
    for tier_num, tier_name, fetch_url, fetch_fn, engine, key in runnable:
        r, ok = _try_tier(tier_num, tier_name, fetch_url, fetch_fn, engine=engine)
        _serp_record(key, ok)
        attempts.append({"tier": tier_num, "engine": key, "ok": ok})
        if ok:
            r["serp_attempts"] = attempts
            if open_keys:
                r["serp_skipped"] = sorted(open_keys)
            return r

    if not query:
        return {
            "error": "Blocked by bot detection and could not extract query for failover.",
            "url": url,
            "serp_attempts": attempts,
        }

    log.error("All SERP tiers failed for query '%s'", query)
    return {
        "error": f"All search engine tiers exhausted for query: {query}",
        "url": url,
        "serp_attempts": attempts,
        "serp_skipped": sorted(open_keys),
    }


# ═══════════════════════════════════════════════════════════════════════════
# MCP TOOLS — CORE SCRAPLING ENGINE
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
def scrape_to_markdown(
    url: str,
    css_selector: str | None = None,
    cookies: str | None = None,
) -> dict:
    """
    START HERE for any single page. ~1s, no browser. Returns clean Markdown.

    Search URLs are handled for you: a 5-tier cascade (Google → stealth →
    DuckDuckGo → Yahoo → Bing) runs automatically and remembers what worked.
    Do NOT add &start= or &page= — the answer usually comes from DuckDuckGo where
    they do nothing. Go deeper by changing the QUERY.

    DO NOT use this on a data file (CSV/JSON/sitemap) or on a page you only want
    to inspect the structure of. Read those inside run_custom_playwright_script
    instead — a file returned here lands in your context and is resent on every
    later step.

    Args:
        url: The URL to scrape.
        css_selector: Optional CSS selector to extract specific content.
        cookies: Optional cookies as "key=val; key2=val2" string.
    """
    def _impl():
        url_ = _validate_url(url)
        c = _parse_cookies(cookies)

        if _is_search_url(url_):
            return _serp_failover(url_, cookies=c, css_selector=css_selector)

        # Normal page: fast fetch with block detection
        res = _fetch_fast(url_, cookies=c)
        raw = _get_html(res)

        # If blocked on a normal page, auto-escalate to stealth
        if _is_blocked(raw):
            log.warning("Fast fetch blocked for %s. Auto-escalating to stealth...", url_)
            try:
                res = _fetch_stealth(url_, cookies=c)
                raw = _get_html(res)
                result = _html_to_markdown(raw, css_selector=css_selector)
                result["url"] = url_
                result["status_code"] = getattr(res, "status", None)
                result["fetcher"] = "stealth (auto-escalated)"
                return result
            except Exception as exc:
                # Fall through and return the (possibly blocked) fast-fetch content,
                # but say so rather than pretending the escalation never happened.
                log.warning("Stealth escalation failed for %s: %s", url_, exc)
                result = _html_to_markdown(raw, css_selector=css_selector)
                result["url"] = url_
                result["status_code"] = getattr(res, "status", None)
                result["fetcher"] = "fast"
                result["warning"] = (
                    f"Page looked bot-blocked and the stealth escalation also failed ({exc}). "
                    "Content may be a challenge page rather than real content."
                )
                return result

        result = _html_to_markdown(raw, css_selector=css_selector)
        result["url"] = url_
        result["status_code"] = getattr(res, "status", None)
        result["fetcher"] = "fast"
        return result
    return _run_with_timeout("scrape_to_markdown", _impl)


@mcp.tool()
def scrape_stealth(
    url: str,
    css_selector: str | None = None,
    cookies: str | None = None,
) -> dict:
    """
    Scrape a URL using the Stealth browser engine (Camoufox anti-bot bypass).
    Use this when scrape_to_markdown returns empty/blocked content (403, CAPTCHA, WAF).

    Args:
        url: The URL to scrape.
        css_selector: Optional CSS selector to extract specific content.
        cookies: Optional cookies as "key=val; key2=val2" string.
    """
    def _impl():
        url_ = _validate_url(url)
        c = _parse_cookies(cookies)
        res = _fetch_stealth(url_, cookies=c)
        raw = _get_html(res)
        result = _html_to_markdown(raw, css_selector=css_selector)
        result["url"] = url_
        result["status_code"] = getattr(res, "status", None)
        result["fetcher"] = "stealth"
        return result
    return _run_with_timeout("scrape_stealth", _impl)


@mcp.tool()
def scrape_dynamic(
    url: str,
    css_selector: str | None = None,
    cookies: str | None = None,
    wait_seconds: float = 2,
) -> dict:
    """
    Scrape a JavaScript-heavy page using headless Chromium rendering.
    Use when scrape_to_markdown returns empty content on SPAs or client-rendered pages.

    Args:
        url: The URL to scrape.
        css_selector: Optional CSS selector to extract specific content.
        cookies: Optional cookies as "key=val; key2=val2" string.
        wait_seconds: Seconds to wait for JS to render (default 2).
    """
    def _impl():
        from playwright.sync_api import sync_playwright
        url_ = _validate_url(url)
        c = _parse_cookies(cookies)

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
                proxy=_pw_proxy(),
            )
            # try/finally so a failed goto cannot leak a Chromium process.
            try:
                context = browser.new_context(
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
                pw_cookies = _format_playwright_cookies(c, url_)
                if pw_cookies:
                    context.add_cookies(pw_cookies)

                page = context.new_page()
                page.goto(url_, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(int(wait_seconds * 1000))
                raw = page.content()
            finally:
                browser.close()

        result = _html_to_markdown(raw, css_selector=css_selector)
        result["url"] = url_
        result["fetcher"] = "dynamic"
        return result
    return _run_with_timeout("scrape_dynamic", _impl)


@mcp.tool()
def screenshot(
    url: str,
    cookies: str | None = None,
    full_page: bool = False,
) -> list:
    """
    Capture a visual PNG screenshot of a URL for AI vision analysis.
    Returns the image as a native binary attachment (not base64 text).

    Note: if the capture exceeds the foreground timeout this returns a job
    descriptor dict instead of the image list. The stored job records that an
    image was produced but omits the binary; re-run the tool to get it inline.

    Args:
        url: The URL to screenshot.
        cookies: Optional cookies as "key=val; key2=val2" string.
        full_page: If True, capture the entire scrollable page.
    """
    def _impl():
        from playwright.sync_api import sync_playwright
        url_ = _validate_url(url)
        c = _parse_cookies(cookies)

        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
                proxy=_pw_proxy(),
            )
            try:
                context = browser.new_context(
                    viewport={"width": 1920, "height": 1080},
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                )
                pw_cookies = _format_playwright_cookies(c, url_)
                if pw_cookies:
                    context.add_cookies(pw_cookies)

                page = context.new_page()
                page.goto(url_, wait_until="domcontentloaded", timeout=20000)
                page.wait_for_timeout(2000)
                raw_bytes = page.screenshot(full_page=full_page)
            finally:
                browser.close()

        return [
            f"Screenshot captured for {url_}",
            Image(data=raw_bytes, format="png"),
        ]
    return _run_with_timeout("screenshot", _impl)


@mcp.tool()
def batch_scrape(
    urls: list[str],
    css_selector: str | None = None,
    cookies: str | None = None,
    fetcher: str = "fast",
) -> dict:
    """
    Scrape 2-15 URLs concurrently. Use this instead of calling scrape_to_markdown
    in a loop — tool calls run SERIALLY, so a loop of 15 takes 15x longer.

    NOT FOR BULK. Every page's full text comes back to you and is then resent on
    every later step. Past ~15 URLs, write a script with
    run_custom_playwright_script that parses server-side and saves to disk.

    Args:
        urls: List of URLs to scrape (max 20).
        css_selector: Optional CSS selector applied to all pages.
        cookies: Optional cookies as "key=val; key2=val2" string.
        fetcher: "fast" (default) or "stealth".
    """
    def _impl():
        c = _parse_cookies(cookies)
        results = []
        errors = []

        # Validate up front so one malformed URL reports itself instead of
        # aborting the whole batch.
        submitted = (urls or [])[:20]
        target_urls = []
        for u in submitted:
            try:
                target_urls.append(_validate_url(u))
            except Exception as exc:
                errors.append({"url": u, "error": str(exc)})

        def _scrape_one(u):
            try:
                res = _fetch_stealth(u, cookies=c) if fetcher == "stealth" else _fetch_fast(u, cookies=c)
                raw = _get_html(res)
                parsed = _html_to_markdown(raw, css_selector=css_selector)
                parsed["url"] = u
                parsed["status_code"] = getattr(res, "status", None)
                parsed["fetcher"] = fetcher
                return parsed
            except Exception as exc:
                return {"url": u, "error": str(exc)}

        if target_urls:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {pool.submit(_scrape_one, u): u for u in target_urls}
                for future in as_completed(futures):
                    r = future.result()
                    (errors if "error" in r else results).append(r)

        return {
            "total_requested": len(submitted),
            "successful": len(results),
            "failed": len(errors),
            "results": results,
            "errors": errors,
        }
    return _run_with_timeout("batch_scrape", _impl)


@mcp.tool()
def crawl_site(
    start_url: str,
    max_pages: int = 10,
    css_selector: str | None = None,
    cookies: str | None = None,
) -> dict:
    """
    BFS web spider. Follows same-domain links from start_url and extracts content.

    Args:
        start_url: The seed URL to begin crawling.
        max_pages: Maximum number of pages to crawl (default 10, max 50).
        css_selector: Optional CSS selector applied to all pages.
        cookies: Optional cookies as "key=val; key2=val2" string.
    """
    def _impl():
        url_ = _validate_url(start_url)
        c = _parse_cookies(cookies)
        max_p = max(1, min(max_pages, 50))
        visited: set[str] = set()
        # `queued` prevents the frontier from filling with duplicates of the same
        # URL; the old version re-appended every link on every page it appeared on.
        queued: set[str] = {url_}
        queue = [url_]
        queue_cap = max_p * 20
        results = []
        failures = 0
        base_domain = urlparse(url_).hostname

        while queue and len(visited) < max_p:
            current = queue.pop(0)
            if current in visited:
                continue
            visited.add(current)
            try:
                res = _fetch_fast(current, cookies=c)
                raw = _get_html(res)
                parsed = _html_to_markdown(raw, css_selector=css_selector)
                parsed["url"] = current
                parsed["status_code"] = getattr(res, "status", None)
                results.append(parsed)

                if not raw or not raw.strip():
                    continue

                # Extract same-domain links
                doc = lxml_html.fromstring(raw)
                for a in doc.cssselect("a[href]"):
                    if len(queue) >= queue_cap:
                        break
                    href = (a.get("href") or "").strip()
                    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                        continue
                    # Drop the fragment — #section links are the same document.
                    full = urljoin(current, href).split("#")[0]
                    if urlparse(full).hostname != base_domain:
                        continue
                    if full in visited or full in queued:
                        continue
                    queued.add(full)
                    queue.append(full)
            except Exception as exc:
                failures += 1
                results.append({"url": current, "error": str(exc)})

        return {
            "pages_crawled": len(results),
            "pages_failed": failures,
            "frontier_remaining": len(queue),
            "results": results,
        }
    return _run_with_timeout("crawl_site", _impl)


@mcp.tool()
def extract_structured(
    url: str,
    item_selector: str,
    fields: dict[str, str],
    cookies: str | None = None,
    fetcher: str = "fast",
) -> dict:
    """
    Extract structured data from repeating elements on a page using CSS selectors.
    Perfect for product grids, tables, directory listings, etc.

    Args:
        url: The URL to scrape.
        item_selector: CSS selector for repeating item containers (e.g., ".product-card").
        fields: Dict mapping field names to CSS selectors relative to each item.
                 Use "::text" suffix for text content, "::attr(href)" for attributes.
                 Example: {"title": "h2::text", "price": ".price::text", "link": "a::attr(href)"}
        cookies: Optional cookies as "key=val; key2=val2" string.
        fetcher: "fast" (default), "stealth", or "dynamic".
    """
    def _impl():
        url_ = _validate_url(url)
        c = _parse_cookies(cookies)
        status_code = None

        if fetcher == "stealth":
            res = _fetch_stealth(url_, cookies=c)
            raw = _get_html(res)
            status_code = getattr(res, "status", None)
        elif fetcher == "dynamic":
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                    proxy=_pw_proxy(),
                )
                try:
                    ctx = browser.new_context()
                    pw_c = _format_playwright_cookies(c, url_)
                    if pw_c:
                        ctx.add_cookies(pw_c)
                    page = ctx.new_page()
                    page.goto(url_, wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_timeout(2000)
                    # Read the HTML directly instead of faking a response object
                    # just to hand it back to _get_html.
                    raw = page.content()
                    status_code = 200
                finally:
                    browser.close()
        else:
            res = _fetch_fast(url_, cookies=c)
            raw = _get_html(res)
            status_code = getattr(res, "status", None)

        if not raw or not raw.strip():
            return {
                "url": url_,
                "item_selector": item_selector,
                "total_items": 0,
                "items": [],
                "fetcher": fetcher,
                "status_code": status_code,
                "warning": "Fetched page was empty — nothing to extract.",
            }

        doc = lxml_html.fromstring(raw)
        items_els = doc.cssselect(item_selector)

        items = []
        for el in items_els:
            row = {}
            for field_name, field_selector in (fields or {}).items():
                vals = _apply_selector(el, field_selector)
                row[field_name] = vals[0] if len(vals) == 1 else (vals or None)
            items.append(row)

        result = {
            "url": url_,
            "item_selector": item_selector,
            "total_items": len(items),
            "items": items,
            "fetcher": fetcher,
            "status_code": status_code,
        }
        if not items:
            result["warning"] = (
                f"item_selector '{item_selector}' matched 0 elements. "
                "The page may be client-rendered — try fetcher='dynamic'."
            )
        return result
    return _run_with_timeout("extract_structured", _impl)


@mcp.tool()
def start_bulk_scrape_job(
    urls: list[str] | None = None,
    url_template: str | None = None,
    page_start: int = 1,
    page_end: int = 10,
    item_selector: str | None = None,
    fields: dict[str, str] | None = None,
    fetcher: str = "fast",
    cookies: str | None = None,
) -> dict:
    """
    Start an enterprise-scale background scraping job. Returns a job_id immediately.
    Use check_scrape_job(job_id) to retrieve results when complete.

    Args:
        urls: Explicit list of URLs to scrape.
        url_template: URL template with {page} placeholder for pagination.
        page_start: Starting page number for template (default 1).
        page_end: Ending page number for template (default 10).
        item_selector: Optional CSS selector for repeating items.
        fields: Optional dict mapping field names to CSS selectors.
        fetcher: "fast" (default) or "stealth".
        cookies: Optional cookies string.
    """
    def _impl():
        target_urls: list[str] = []
        rejected: list[dict] = []

        for u in (urls or []):
            try:
                target_urls.append(_validate_url(u))
            except Exception as exc:
                rejected.append({"url": u, "error": str(exc)})

        if url_template:
            if page_end < page_start:
                return {"error": f"page_end ({page_end}) is before page_start ({page_start})."}
            if "{page}" not in url_template:
                return {"error": "url_template must contain the '{page}' placeholder."}
            for pg in range(page_start, page_end + 1):
                try:
                    target_urls.append(_validate_url(url_template.replace("{page}", str(pg))))
                except Exception as exc:
                    rejected.append({"url": url_template, "page": pg, "error": str(exc)})

        if not target_urls:
            return {
                "error": "No valid URLs provided. Supply a 'urls' list or a 'url_template'.",
                "rejected": rejected,
            }

        truncated = 0
        if len(target_urls) > MAX_BULK_URLS:
            truncated = len(target_urls) - MAX_BULK_URLS
            target_urls = target_urls[:MAX_BULK_URLS]
            log.warning("Bulk job truncated to %d URLs (%d dropped).", MAX_BULK_URLS, truncated)

        c = _parse_cookies(cookies)
        job_id = f"job_{uuid.uuid4().hex[:12]}"
        use_stealth = fetcher == "stealth"
        job_fields = fields or {}

        # Bind the session up front so every page this job scrapes lands in the
        # research run that requested it, even though the work finishes later.
        with _sessions_lock:
            _bound = _resolve_session_locked()
            bound_session_id = _bound["session_id"] if _bound else None

        _register_job({
            "id": job_id,
            "status": "processing",
            "kind": "bulk_scrape",
            "total_urls": len(target_urls),
            "processed_count": 0,
            "total_items_extracted": 0,
            "urls": target_urls,
            "item_selector": item_selector,
            "fields": job_fields,
            "fetcher": fetcher,
            "proxies": _get_proxy_pool(),
            "cookies": c,
            "created_at": datetime.now().isoformat(),
            "items": [],
            "failed": rejected.copy(),
        })

        def _process():
            processed = 0
            for u in target_urls:
                # Fetching happens OUTSIDE the lock — only the bookkeeping is guarded.
                try:
                    res = _fetch_stealth(u, cookies=c) if use_stealth else _fetch_fast(u, cookies=c)
                    raw = _get_html(res)

                    new_items = []
                    if item_selector and job_fields:
                        if raw and raw.strip():
                            doc = lxml_html.fromstring(raw)
                            for el in doc.cssselect(item_selector):
                                row = {}
                                for fn, fs in job_fields.items():
                                    vals = _apply_selector(el, fs)
                                    row[fn] = vals[0] if len(vals) == 1 else (vals or None)
                                new_items.append(row)
                        _record_in_session(
                            "bulk_scrape",
                            {"url": u, "items": new_items, "status_code": getattr(res, "status", None)},
                            session_id=bound_session_id,
                        )
                    else:
                        parsed = _html_to_markdown(raw)
                        parsed["url"] = u
                        parsed["status_code"] = getattr(res, "status", None)
                        parsed["fetcher"] = fetcher
                        new_items.append(parsed)
                        _record_in_session("bulk_scrape", parsed, session_id=bound_session_id)

                    with _jobs_lock:
                        job = _jobs_db.get(job_id)
                        if job is None:
                            return  # Evicted — stop burning bandwidth.
                        job["items"].extend(_json_safe(new_items))
                        job["total_items_extracted"] += len(new_items)
                        job["processed_count"] += 1
                except Exception as exc:
                    with _jobs_lock:
                        job = _jobs_db.get(job_id)
                        if job is None:
                            return
                        job["failed"].append({"url": u, "error": str(exc)})
                        job["processed_count"] += 1

                processed += 1
                # Checkpoint periodically so a restart mid-job does not lose everything.
                if processed % 10 == 0:
                    with _jobs_lock:
                        job = _jobs_db.get(job_id)
                        if job is not None:
                            _persist_job(job)

            with _jobs_lock:
                job = _jobs_db.get(job_id)
                if job is None:
                    return
                job["status"] = "completed"
                job["completed_at"] = datetime.now().isoformat()
                _persist_job(job)
            log.info("Bulk job %s completed (%d URLs).", job_id, len(target_urls))

        _bulk_job_pool.submit(_process)

        response = {
            "job_id": job_id,
            "status": "processing",
            "total_urls": len(target_urls),
            "message": f"Bulk job submitted! Call check_scrape_job('{job_id}') to retrieve results.",
        }
        if rejected:
            response["rejected_urls"] = rejected
        if truncated:
            response["truncated"] = f"{truncated} URL(s) dropped — the per-job cap is {MAX_BULK_URLS}."
        return response
    return _run_with_timeout("start_bulk_scrape_job", _impl)


@mcp.tool()
def check_scrape_job(job_id: str) -> dict:
    """
    Poll a job_id every ~5s until status is no longer "processing". Never re-run
    the original call — that duplicates the work.

    Returns items too, so for a large job read the COUNTS here and get the rows
    from the dataset on disk. Results are capped before reaching you.

    Args:
        job_id: Job identifier returned by start_bulk_scrape_job or an offloaded tool.

    Returns:
        status ("processing" | "completed" | "failed" | "interrupted" |
        "not_found"), progress counters, and the extracted items.
    """
    with _jobs_lock:
        job = _jobs_db.get(job_id)
        if not job:
            return {"error": f"Job '{job_id}' not found.", "status": "not_found", "job_id": job_id}

        # Snapshot under the lock, then serialise — the worker thread may be
        # appending to items while this call is in flight.
        payload = {
            "job_id": job["id"],
            "status": job["status"],
            "total_urls": job.get("total_urls", 0),
            "processed_count": job.get("processed_count", 0),
            "total_items_extracted": job.get("total_items_extracted", 0),
            "created_at": job.get("created_at"),
            "completed_at": job.get("completed_at"),
            "failed_urls_count": len(job.get("failed", [])),
            "failed_urls": job.get("failed", [])[:20],
            "items": list(job.get("items", [])),
        }
        if job.get("error"):
            payload["error"] = job["error"]

    return _json_safe(payload)


# ═══════════════════════════════════════════════════════════════════════════
# MCP TOOLS — RESEARCH SESSION LEDGER
# ═══════════════════════════════════════════════════════════════════════════
# These three run INLINE rather than through _run_with_timeout. They touch no
# network — just memory and local disk — so they need no timeout ceiling, and
# putting them through the gated pool was actively harmful: once the pool filled
# with slow scrapes, opening or sealing a session was rejected with
# server_saturated. You must always be able to seal a session, especially when
# the server is busy, or the dataset is the thing you lose.

@mcp.tool()
def start_research_session(user_prompt: str, label: str | None = None,
                           mode: str = "research") -> dict:
    """
    CALL THIS FIRST, before any scraping. Pass the user's request VERBATIM.

    CHOOSE THE MODE — it is enforced by the server, not a suggestion:

      mode="mine"      "get me the data / build a list / all of X"
                       Content is NOT returned to you. Scraping tools give back
                       ~600 chars, just enough to confirm a fetch worked. Do the
                       real work inside run_custom_playwright_script, save rows to
                       /app/datasets/, and mcp_save() only counts and a path.
                       Expect ~10 tool calls for a whole harvest.

      mode="research"  "what / why / compare / should we"
                       Content comes back (capped ~4000 chars) so you can quote
                       evidence and answer.

    Picking "research" for a harvest is the most expensive mistake available to
    you: every page you read is resent on every later step.

    The server cannot see your conversation, so user_prompt is the only record of
    what question the dataset answers. Everything scraped is captured to disk
    automatically — never keep content in context to "remember" it.

    Args:
        user_prompt: The user's request, copied verbatim.
        label: Optional short dataset name (e.g. "nifty500-financials").
        mode: "mine" or "research" (default "research").

    Returns:
        The session_id and the active mode. The dataset is never returned to you.
    """
    with _sessions_lock:
        # Seal whatever is open so two runs never braid together.
        if _active_session_id:
            prev = _sessions.get(_active_session_id)
            if prev and prev["status"] == "active":
                _seal_session_locked(prev["session_id"], reason="superseded")
        session = _new_session_locked(user_prompt=user_prompt, label=label, mode=mode)
        _write_session_meta_locked(session)
        resolved = session["mode"]
        return {
            "session_id": session["session_id"],
            "status": "active",
            "mode": resolved,
            "result_cap_chars": MCP_MINE_RESULT_CHARS if resolved == "mine" else MCP_MAX_RESULT_CHARS,
            "label": label,
            "captured_prompt": bool(user_prompt),
            "dataset_path": _dataset_path(session["session_id"]),
            "message": (
                "MINE mode. Scraping tools will NOT return page content — it goes "
                "straight to disk. Use run_custom_playwright_script for the real work "
                "and mcp_save() a summary."
                if resolved == "mine" else
                "RESEARCH mode. Page content is returned, capped. Quote evidence rather "
                "than carrying whole pages."
            ),
        }


@mcp.tool()
def finalize_research_session(session_id: str | None = None, note: str | None = None) -> dict:
    """
    Seal the research session and consolidate everything into one dataset.json:
    the user's prompt, every URL touched, and the full markdown of every page.

    Call this when the research is finished. If you forget, the session is sealed
    automatically once it goes idle — nothing is lost either way.

    Args:
        session_id: Defaults to the currently active session.
        note: Optional closing note stored alongside the dataset.

    Returns:
        A small manifest: counts, totals and the on-disk path. The dataset itself
        stays on disk and is deliberately not returned.
    """
    with _sessions_lock:
        target = session_id or _active_session_id
        if not target:
            return {"status": "no_session", "message": "No research session is open."}
        if note:
            s = _sessions.get(target)
            if s is not None:
                s.setdefault("intents", []).append(note)
        return _seal_session_locked(target, reason="explicit")


@mcp.tool()
def research_session_status(session_id: str | None = None) -> dict:
    """
    Report progress on a research session without returning any scraped content.

    Use this to confirm capture is working mid-run. It returns counts and URLs
    only — never page bodies — so it is cheap to call repeatedly.

    Args:
        session_id: Defaults to the currently active session.
    """
    with _sessions_lock:
        target = session_id or _active_session_id
        if not target:
            return {"status": "no_session", "message": "No research session is open."}
        s = _sessions.get(target)
        if s is None:
            return {"status": "not_found", "session_id": target}
        return {
            "session_id": s["session_id"],
            "status": s["status"],
            "mode": s.get("mode") or "research",
            "label": s.get("label"),
            "user_prompt": s.get("user_prompt"),
            "created_at": s.get("created_at"),
            "last_activity_at": s.get("last_activity_at"),
            "pages_captured": len(s["pages_index"]),
            "words_captured": sum(p.get("word_count") or 0 for p in s["pages_index"].values()),
            "tool_calls": len(s.get("tool_calls", [])),
            "duplicates_skipped": s.get("duplicates_skipped", 0),
            "errors": len(s.get("errors", [])),
            "urls": list(s["pages_index"].keys()),
            "dataset_path": _dataset_path(s["session_id"]),
        }


# ═══════════════════════════════════════════════════════════════════════════
# BROWSER AUTOMATION (GOD MODE)
# ═══════════════════════════════════════════════════════════════════════════

# Injected above every custom script. Its whole purpose is to make Camoufox the
# DEFAULT engine for custom scripts without asking the script author to know the
# difference between the two APIs.
#
# Camoufox is the right default here: a custom script is almost always written
# BECAUSE the ordinary tools came back blocked or empty, which means the target is
# defending itself. Handing those cases to detectable Chromium is backwards.
#
# It cannot be done with a string replace, because the two APIs differ in shape —
# Playwright is `with sync_playwright() as p: p.chromium.launch()`, Camoufox is
# `Camoufox(...).start()`. So the script calls mcp_new_page() and the engine choice
# stays here.
_SCRIPT_PRELUDE = '''
# ─── injected by run_custom_playwright_script ──────────────────────────────────
import json as _mcp_json
import os as _mcp_os

MCP_ENGINE = "__MCP_ENGINE__"
MCP_COOKIES_PATH = "/tmp/cookies.json"
MCP_OUTPUT_PATH = "/tmp/scraper_output.json"
MCP_PARAMS_PATH = "/tmp/script_params.json"


def mcp_params(default=None):
    """Inputs passed by the caller. Read these instead of hardcoding values, and the
    same script can be re-run later with different arguments — including over HTTP."""
    try:
        with open(MCP_PARAMS_PATH, encoding="utf-8") as _f:
            return _mcp_json.load(_f) or (default or {})
    except Exception:
        return default or {}


def _mcp_dispose(obj):
    """Tear down whatever we were given, without assuming which method it has.

    Camoufox exposes start() but NOT stop(); the Playwright context manager has both;
    a raw Browser has close(). Assuming stop() exists is how the first version of this
    prelude died with AttributeError before it ever returned. This mirrors
    _dispose_browser_object in server.py — duplicated deliberately, because this code
    is injected into a separate subprocess and cannot import it.
    """
    if obj is None:
        return
    for _attr in ("stop", "close"):
        _fn = getattr(obj, _attr, None)
        if callable(_fn):
            try:
                _fn()
                return
            except Exception:
                pass
    try:
        obj.__exit__(None, None, None)
        return
    except Exception:
        pass
    for _attr in ("_playwright", "playwright"):
        _inner = getattr(obj, _attr, None)
        if _inner is None or _inner is obj:
            continue
        _fn = getattr(_inner, "stop", None)
        if callable(_fn):
            try:
                _fn()
                return
            except Exception:
                pass


def mcp_launch(headless=True, **kwargs):
    """Launch the engine this tool was called with. Returns (browser, cleanup)."""
    if MCP_ENGINE == "camoufox":
        from camoufox.sync_api import Camoufox
        # This runs inside the injected prelude, where server.py's helpers do not exist:
        # read the egress proxy straight from the environment entrypoint.sh exported.
        _egress = _mcp_os.environ.get("SCRAPA_EGRESS_PROXY")
        kwargs.setdefault("proxy", {"server": _egress} if _egress else None)
        _cf = Camoufox(headless=headless, **kwargs)
        _browser = _cf.start()
        if _browser is None:
            _browser = getattr(_cf, "browser", None)
        if _browser is None:
            raise RuntimeError("Camoufox.start() produced no browser object.")
        return _browser, (lambda: _mcp_dispose(_cf))
    from playwright.sync_api import sync_playwright
    _pw = sync_playwright().start()
    _browser = _pw.chromium.launch(
        headless=headless,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
        proxy=kwargs.get("proxy") or ({"server": _mcp_os.environ["SCRAPA_EGRESS_PROXY"]}
                                      if _mcp_os.environ.get("SCRAPA_EGRESS_PROXY") else None),
    )
    return _browser, (lambda: _mcp_dispose(_pw))


def mcp_new_page(headless=True, **kwargs):
    """The one call most scripts need. Returns (page, cleanup)."""
    _browser, _cleanup = mcp_launch(headless=headless, **kwargs)
    if MCP_ENGINE == "camoufox":
        # Playwright sends `isMobile` in setDefaultViewport, which Camoufox's Firefox
        # build rejects; no_viewport avoids it and matches the window size anyway.
        try:
            _page = _browser.new_page(no_viewport=True)
        except Exception:
            _page = _browser.new_page()
    else:
        _page = _browser.new_page()
    return _page, _cleanup


def mcp_cookies():
    """Cookies passed to the tool, as a list ready for context.add_cookies()."""
    try:
        with open(MCP_COOKIES_PATH, encoding="utf-8") as _f:
            _loaded = _mcp_json.load(_f)
        return _loaded if isinstance(_loaded, list) else []
    except Exception:
        return []


def mcp_drive_put(local_path, remote_path, delete_local=False):
    """Upload a file to scrapa's Google Drive folder and return a share link that
    anyone with the link can open. Use it for outputs people download, so they do not
    sit on the 0.45 GB volume. Returns None when Drive is not configured
    (SCRAPA_DRIVE_REMOTE unset or rclone missing), so the caller can keep the file
    local instead. Raises RuntimeError with rclone's message when an upload fails.

    Uploading to the same remote_path again replaces the file in place, so its link
    stays the same across runs."""
    import shutil as _mcp_shutil
    import subprocess as _mcp_sp
    _remote = _mcp_os.environ.get("SCRAPA_DRIVE_REMOTE")  # e.g. "gdrive:scrapa"
    if not _remote or not _mcp_shutil.which("rclone"):
        return None
    # Straight from Railway to Google: the phone exit node is only for Indian sites.
    _env = {k: v for k, v in _mcp_os.environ.items()
            if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    _dest = _remote.rstrip("/") + "/" + remote_path.lstrip("/")
    for _cmd, _timeout in ((["rclone", "copyto", local_path, _dest], 900), (["rclone", "link", _dest], 120)):
        _res = _mcp_sp.run(_cmd, env=_env, capture_output=True, text=True, timeout=_timeout)
        if _res.returncode != 0:
            raise RuntimeError(f"rclone {_cmd[1]} failed: {(_res.stderr or _res.stdout).strip()[-400:]}")
    if delete_local:
        _mcp_os.remove(local_path)
    return _res.stdout.strip()


def mcp_save(data):
    """Write the tool's return value. Call this or the tool reports no output."""
    with open(MCP_OUTPUT_PATH, "w", encoding="utf-8") as _f:
        _mcp_json.dump(data, _f, ensure_ascii=False, indent=2)
# ─── end injected ─────────────────────────────────────────────────────────────

'''


@mcp.tool()
def run_custom_playwright_script(
    script_code: str,
    cookies: str | None = None,
    engine: str = "camoufox",
    description: str | None = None,
    params: dict | None = None,
    save_as: str | None = None,
    timeout_seconds: int | None = None,
    workflow_spec: dict | None = None,
) -> dict:
    """
    THE TOOL FOR BULK WORK. Runs real Python in the container: fetch concurrently,
    parse server-side, save to disk, return only a summary. This is how you harvest
    hundreds of pages for ~1KB of context instead of megabytes.

    Use it for: any job over ~15 pages, recon on a page's STRUCTURE, intercepting
    network JSON, reading a CSV/sitemap, anything the other tools return too much for.

    ══ STEP ONE, BEFORE ANY SELECTOR: IS THE DATA IN THE HTML OR IN AN XHR? ══

    Fetch the raw HTML and search it for a value you can see on the page. That one
    check decides the entire approach, and getting it wrong wastes the whole job:

      Found in the HTML  -> server-rendered. Parse it with Fetcher. ~20x faster than
                            a browser and there is nothing to intercept.
      NOT in the HTML    -> client-rendered. THE API IS THE TARGET AND THE DOM IS A
                            DECOY. Run api_discovery (saved script) or attach a
                            page.on('response') hook, find the JSON call, and replay
                            THAT. Do not write DOM selectors.

    Do not start from robots.txt or a sitemap on a dashboard or any app behind a
    login. Those map a URL universe, which is what content sites have; an app's data
    is not addressable by URL. Measured cost of getting this backwards on one such
    metrics dashboard: robots.txt returned no rules, route "discovery" found 2
    locations because the picker is a JS widget rather than links, 49 crawled URLs
    collapsed to 23 identical pages because the route never drove the data, the metric
    VALUES were unreachable inside canvas/SVG where innerText cannot see them, and the
    real payload — 65,773 bytes per call from ONE POST endpoint — was being watched
    and truncated to 300 bytes the whole time. Four runs to find what one look at the
    network tab shows.

    Symptoms you are on the wrong side of this: identical page text across different
    URLs, labels present but values missing, charts with no numbers in the text,
    `__NEXT_DATA__`/`__NUXT__` in the source, or a page that needs a click to populate.

    For an authenticated API, do not extract the token. Load the page so it
    authenticates itself, then issue calls through the page's own fetch() inside
    page.evaluate — the browser attaches Authorization and cookies exactly as the app
    does, and no credential is ever read or stored. See the seeded api_discovery
    workflow for the pattern.

    INJECTED HELPERS — write against these, never launch a browser yourself
    (doing so silently loses stealth):

        page, done = mcp_new_page()      # chosen engine, correctly configured
        mcp_save({...})                  # <- the ONLY thing returned to you
        mcp_cookies()                    # cookies you passed in
        done()                           # always, in a finally block

    ALWAYS put embedded JavaScript in a RAW Python string — r\"\"\"...\"\"\" — never a
    plain one. Python eats \\n \\t \\r before the browser sees them, so
    `page.evaluate(\"\"\"...split(/\\n+/)...\"\"\")` reaches Firefox as a regex broken
    across two lines and throws "unterminated regular expression literal" on EVERY
    page. A neighbouring /\\s+/g works fine, because \\s is not a Python escape — which
    is what makes this so easy to blame on the wrong line. This tool warns you when it
    spots it.

    For static HTML skip the browser entirely — `from scrapling import Fetcher` is
    ~20x faster than a page load.

    mcp_save() MUST BE A SUMMARY: counts, file paths, ONE sample record. Never the
    rows themselves. Write those to /app/datasets/<run>/ as JSONL.

    WHEN PILOTING, mcp_save() must include the extracted KEY NAMES and table COLUMN
    HEADERS, not just values. A parse failure does not raise — it returns a plausible
    wrong key or a silently empty field, and you cannot catch that without seeing the
    names. Verify them against what recon reported before scaling.

    Parsing gotcha worth knowing: if a table yields 0 rows, its rows are not under
    <tbody>. Use `t.cssselect("tbody tr") or t.cssselect("tr")`.

    Be polite: 3-5 concurrent, back off on HTTP 429 (5s → 15s → 35s).

    THIS TOOL IS THE SCRATCHPAD, NOT THE FINISH LINE. Use it without description for
    recon, API discovery, pilots and debugging. Once the full scrape works, rewrite it
    as one reusable program and call publish_workflow. Never leave the user with a
    one-chunk worker or a script that needs an agent to calculate and orchestrate the
    remaining calls.

    Expect a job_id (scripts exceed 25s); poll check_scrape_job.

    description, save_as and workflow_spec are publication internals retained for API
    compatibility. Agents should publish through publish_workflow, whose contract is
    explicit and whose verified result becomes the saved workflow's evidence.

    BEFORE writing anything, call list_scripts() — if a proven script already does
    this, reuse it and skip recon, pilot and the debug cycle entirely.

    Read inputs with mcp_params() instead of hardcoding them, so the saved script stays
    reusable with different arguments.

    Args:
        script_code: The Python script to execute.
        cookies: Optional cookies (Netscape TSV or a JSON array).
        engine: "camoufox" (default, stealth Firefox) or "chromium" (CDP/Chrome flags).
        description: Publication description. Omit for scratch runs; use publish_workflow.
        params: Values the script reads via mcp_params().
        save_as: Publication name. Omit for scratch runs; use publish_workflow.
        timeout_seconds: Optional execution budget. Saved HTTP workflows
            automatically receive the long-running saved-script budget.
        workflow_spec: Publication contract. Omit for scratch runs; use publish_workflow.

    Returns:
        Whatever the script passed to mcp_save(), plus saved_as when it was stored.
    """
    effective_timeout = max(
        1,
        min(
            int(timeout_seconds or MCP_SCRIPT_TIMEOUT_SECONDS),
            SAVED_SCRIPT_TIMEOUT_SECONDS,
        ),
    )

    def _impl():
        if not ALLOW_CODE_EXECUTION:
            return dict(_CODE_EXECUTION_REFUSAL)
        import subprocess

        if not script_code or not script_code.strip():
            return {"error": "script_code was empty."}

        chosen = (engine or "camoufox").strip().lower()
        if chosen not in ("camoufox", "chromium"):
            return {"error": f"engine must be 'camoufox' or 'chromium', got {engine!r}."}

        # Playwright's firefox/webkit binaries are not installed, so those calls can
        # only ever fail. Redirect them to chromium — the one engine that answers to
        # the Playwright API. Scripts wanting stealth should call mcp_new_page().
        patched_code = (
            script_code
            .replace("p.firefox.launch", "p.chromium.launch")
            .replace("p.webkit.launch", "p.chromium.launch")
            .replace("browser_type.launch", "p.chromium.launch")
        )

        # A script that launches its own Chromium has opted out of the engine choice.
        # Say so in the result rather than letting it silently run un-stealthed.
        engine_warning = None
        if chosen == "camoufox" and "chromium.launch" in patched_code:
            engine_warning = (
                "engine='camoufox' was requested but this script launches Chromium "
                "directly, so it ran WITHOUT stealth. Use `page, done = mcp_new_page()` "
                "to get the stealth engine."
            )
            log.warning("Custom script requested camoufox but launches Chromium itself.")

        js_warnings = _check_js_escaping(script_code)
        if js_warnings:
            for w in js_warnings:
                log.warning("Custom script JS escaping risk — %s", w)

        # Every execution needs isolated staging files. Saved scripts can run in
        # parallel, and shared /tmp paths let one job overwrite another job's params
        # and output while it is still running.
        run_token = uuid.uuid4().hex
        cookies_file = f"/tmp/cookies_{run_token}.json"
        params_file = f"/tmp/script_params_{run_token}.json"
        output_file = f"/tmp/scraper_output_{run_token}.json"
        script_path = f"/tmp/custom_scraper_{run_token}.py"
        staged_files = (cookies_file, params_file, output_file, script_path)

        patched_prelude = (
            _SCRIPT_PRELUDE
            .replace("__MCP_ENGINE__", chosen)
            .replace('"/tmp/cookies.json"', json.dumps(cookies_file))
            .replace('"/tmp/script_params.json"', json.dumps(params_file))
            .replace('"/tmp/scraper_output.json"', json.dumps(output_file))
        )
        patched_code = patched_prelude + patched_code

        # Parse cookies (Netscape TSV or a JSON array)
        final_cookies = "[]"
        if cookies:
            raw_cookies = cookies.strip()
            if raw_cookies.startswith("[") and raw_cookies.endswith("]"):
                final_cookies = raw_cookies
            else:
                parsed = []
                for line in raw_cookies.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    parts = line.split("\t")
                    if len(parts) >= 7:
                        # domain, flag, path, secure, expiration, name, value
                        parsed.append({
                            "domain": parts[0],
                            "path": parts[2],
                            "name": parts[5],
                            "value": parts[6],
                            "secure": parts[3].upper() == "TRUE",
                        })
                final_cookies = json.dumps(parsed) if parsed else raw_cookies

        try:
            with open(cookies_file, "w", encoding="utf-8") as f:
                f.write(final_cookies)
            with open(params_file, "w", encoding="utf-8") as f:
                json.dump(params or {}, f, ensure_ascii=False)
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(patched_code)
        except OSError as exc:
            for path in staged_files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return {"error": f"Could not stage the script: {exc}"}

        started_at = time.time()
        try:
            result = subprocess.run(
                ["python", script_path],
                capture_output=True, text=True, timeout=effective_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # A killed script has usually still written most of its work to disk.
            # Returning a bare error threw that away: a 500-company harvest died at
            # 260 and nothing said where those 260 had gone. Salvage and report.
            salvaged = _files_written_since(started_at)
            partial = None
            if os.path.exists(output_file):
                try:
                    with open(output_file, "r", encoding="utf-8") as f:
                        partial = json.load(f)
                except Exception:
                    partial = None
            timeout_payload = {
                "status": "timeout",
                "error": f"Script exceeded its execution budget "
                         f"({effective_timeout}s) and was killed.",
                "seconds": round(time.time() - started_at, 1),
                "partial_data": partial,
                "files_written": salvaged,
                "stdout": (exc.stdout or b"").decode("utf-8", "ignore")[-1500:]
                          if isinstance(exc.stdout, bytes) else (exc.stdout or "")[-1500:],
                "stderr": (exc.stderr or b"").decode("utf-8", "ignore")[-1500:]
                          if isinstance(exc.stderr, bytes) else (exc.stderr or "")[-1500:],
                "hint": "The listed files are real output — do NOT re-run the whole "
                        "harvest. Run a consolidation script over them, and process the "
                        "remaining items in a second job.",
            }
            for path in staged_files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return timeout_payload
        except Exception as exc:
            for path in staged_files:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return {"error": str(exc), "status": "error"}

        if os.path.exists(output_file):
            try:
                with open(output_file, "r", encoding="utf-8") as f:
                    output_data = json.load(f)
            except Exception as exc:
                output_data = {"error": f"Failed to parse {output_file}: {exc}"}
        else:
            output_data = {
                "error": f"Script did not create {output_file}. Call mcp_save(data) "
                         f"to return a result.",
                "stdout": result.stdout,
                "stderr": result.stderr,
            }

        total_failure = _looks_like_total_failure(output_data)
        succeeded = (result.returncode == 0
                     and not (isinstance(output_data, dict) and output_data.get("error"))
                     and not total_failure)
        saved = None
        publication_issues: list[str] = []
        if succeeded and description:
            publication_issues = _workflow_publication_issues(
                script_code, workflow_spec, output_data
            )
            if not publication_issues:
                rows = output_data.get("records_written")
                verified_at = datetime.now().isoformat()
                saved = _save_script(
                    script_code,
                    description,
                    chosen,
                    name=save_as,
                    stats={
                        "last_rows": rows,
                        "publication_status": "verified",
                        "published_at": verified_at,
                        "verified_at": verified_at,
                        "code_sha256": hashlib.sha256(
                            script_code.encode("utf-8")
                        ).hexdigest(),
                        "workflow_spec": _json_safe(workflow_spec),
                        "verification": _workflow_verification_summary(output_data),
                    },
                )

        response_payload = {
            "status": ("publication_rejected" if publication_issues
                       else "success" if succeeded
                       else "failed_every_unit" if total_failure
                       else "error"),
            "engine": chosen,
            **({"why": total_failure,
                "not_saved": "A script that produced no output is not saved to the "
                             "library. Fix it and re-run.",
                "next": "Read the failures file the script wrote, fix the cause, re-run. "
                        "Do NOT hand this off as a completed job."} if total_failure else {}),
            **({"js_escaping_warnings": js_warnings,
                "js_escaping_note": "Embedded JS is in a non-raw Python string. This is "
                                    "the most common cause of every-page-failed runs: "
                                    "Python converts the escape before the browser sees "
                                    "it, breaking regex and string literals."}
               if js_warnings else {}),
            **({"saved_as": saved["name"],
                "reuse_hint": f"Re-run later with run_saved_script('{saved['name']}') "
                              f"or POST /scripts/{saved['name']}/run — no code needed."}
               if saved else {}),
            **({"publication": {
                    "status": "rejected",
                    "issues": publication_issues,
                    "next": "Fix the candidate and call publish_workflow again. The "
                            "successful scratch output was preserved, but this code was "
                            "not added to the reusable workflow library.",
                }} if publication_issues else {}),
            **({"engine_warning": engine_warning} if engine_warning else {}),
            "returncode": result.returncode,
            "stdout": (result.stdout or "")[-2000:],
            "stderr": (result.stderr or "")[-2000:],
            "data": output_data,
        }
        for path in staged_files:
            try:
                os.remove(path)
            except OSError:
                pass
        return response_payload

    if getattr(_direct_run, "on", False):
        try:
            return _impl()
        except Exception as exc:
            log.exception("Direct saved-script run failed.")
            return {"status": "failed", "error": str(exc), "error_type": type(exc).__name__}
    return _run_with_timeout(
        "run_custom_playwright_script",
        _impl,
        background_timeout_seconds=effective_timeout + 120,
    )


# ---------------------------------------------------------------------------
# Visual browser session state
# ---------------------------------------------------------------------------
# Only ever touched from the single _god_mode_pool thread, which is what makes
# the sync Playwright objects safe to reuse across calls.
_browser_playwright = None
_browser_context = None
_browser_pages: list = []
_browser_console = deque(maxlen=200)
_browser_events = deque(maxlen=100)
_browser_engine: str | None = None

BROWSER_WIDTH = int(os.environ.get("MCP_BROWSER_WIDTH", "1280"))
BROWSER_HEIGHT = int(os.environ.get("MCP_BROWSER_HEIGHT", "800"))
# Screenshots go back to the agent as images, so every pixel costs tokens. JPEG at
# this quality is roughly a fifth the size of PNG with no loss of legibility for
# reading labels and layout.
BROWSER_JPEG_QUALITY = int(os.environ.get("MCP_BROWSER_JPEG_QUALITY", "72"))
BROWSER_SETTLE_MS = int(os.environ.get("MCP_BROWSER_SETTLE_MS", "700"))
BROWSER_NAV_TIMEOUT_MS = int(os.environ.get("MCP_BROWSER_NAV_TIMEOUT_MS", "15000"))


# Marks every visible interactive element with a number, draws a labelled box over
# it, and returns the index. This is the whole trick: the agent never writes a CSS
# selector, it reads a number off a picture and says "click 7". Guessing selectors
# blind is what made the old execute_browser_script so unreliable.
#
# The number is also stamped onto the element as data-mcp-ref, so a later action
# can resolve ref 7 back to the same DOM node. If the page re-renders, the
# attribute vanishes with the node and the action fails loudly instead of clicking
# whatever now happens to sit in that position.
_ANNOTATE_JS = r"""
() => {
  const MARK = 'data-mcp-ref';
  const OVERLAY = '__mcp_overlay__';

  const old = document.getElementById(OVERLAY);
  if (old) old.remove();
  document.querySelectorAll('[' + MARK + ']').forEach(e => e.removeAttribute(MARK));

  const SEL = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary',
    '[role=button]', '[role=link]', '[role=checkbox]', '[role=radio]',
    '[role=tab]', '[role=menuitem]', '[role=switch]', '[role=combobox]',
    '[role=textbox]', '[role=option]', '[onclick]',
    '[contenteditable=""]', '[contenteditable=true]',
    '[tabindex]:not([tabindex="-1"])'
  ].join(',');

  const vw = window.innerWidth, vh = window.innerHeight;
  const out = [];
  let idx = 0;

  const overlay = document.createElement('div');
  overlay.id = OVERLAY;
  overlay.style.cssText =
    'position:fixed;left:0;top:0;right:0;bottom:0;z-index:2147483647;pointer-events:none;';

  for (const el of Array.from(document.querySelectorAll(SEL))) {
    let cs;
    try { cs = getComputedStyle(el); } catch (e) { continue; }
    if (!cs || cs.visibility === 'hidden' || cs.display === 'none') continue;
    if (parseFloat(cs.opacity || '1') < 0.05) continue;

    const r = el.getBoundingClientRect();
    if (r.width < 6 || r.height < 6) continue;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;

    // Skip elements nested inside one already marked, so a button wrapping a span
    // does not produce two refs for the same click target. Document order means
    // ancestors are always seen first.
    let anc = el.parentElement, nested = false;
    while (anc) {
      if (anc.hasAttribute && anc.hasAttribute(MARK)) { nested = true; break; }
      anc = anc.parentElement;
    }
    if (nested) continue;

    // Fallback chain, widest to narrowest. The last few matter more than they look:
    // real pages are full of icon-only links (vote arrows, close buttons) whose text
    // is empty, and an agent shown a bare "[7] <a>" cannot tell them apart.
    let label = el.getAttribute('aria-label')
      || el.getAttribute('placeholder')
      || el.getAttribute('alt')
      || ((el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') ? (el.value || '') : '')
      || (el.innerText || el.textContent || '')
      || el.getAttribute('title')
      || el.getAttribute('name')
      || (function () {
            // an icon's alt text, or a nested aria-label
            const img = el.querySelector && el.querySelector('img[alt]');
            if (img && img.alt) return img.alt;
            const inner = el.querySelector && el.querySelector('[aria-label]');
            if (inner) return inner.getAttribute('aria-label');
            return '';
         })()
      || el.getAttribute('id')
      || '';
    label = String(label).replace(/\s+/g, ' ').trim().slice(0, 90);

    idx += 1;
    el.setAttribute(MARK, String(idx));

    let checked = null;
    if (el.type === 'checkbox' || el.type === 'radio') checked = !!el.checked;

    out.push({
      ref: idx,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || el.getAttribute('role') || null,
      label: label,
      href: el.tagName === 'A' && el.href ? String(el.href).slice(0, 200) : null,
      disabled: !!el.disabled,
      checked: checked,
      box: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)]
    });

    const box = document.createElement('div');
    box.style.cssText =
      'position:fixed;left:' + r.left + 'px;top:' + r.top + 'px;width:' + r.width +
      'px;height:' + r.height + 'px;border:2px solid #FF008C;box-sizing:border-box;' +
      'pointer-events:none;';
    const tag = document.createElement('div');
    tag.textContent = String(idx);
    tag.style.cssText =
      'position:fixed;left:' + Math.max(0, r.left) + 'px;top:' + Math.max(0, r.top - 15) +
      'px;background:#FF008C;color:#fff;font:bold 11px monospace;padding:1px 4px;' +
      'border-radius:2px;pointer-events:none;line-height:13px;';
    overlay.appendChild(box);
    overlay.appendChild(tag);
  }

  if (document.body) document.body.appendChild(overlay);

  return {
    elements: out,
    url: location.href,
    title: document.title || '',
    scroll_y: Math.round(window.scrollY || 0),
    page_height: Math.round((document.body && document.body.scrollHeight) || 0),
    viewport: [vw, vh]
  };
}
"""

# Removes only the overlay. The data-mcp-ref attributes survive, so refs handed out
# by the last observation still resolve.
_CLEAR_OVERLAY_JS = r"""
() => { const o = document.getElementById('__mcp_overlay__'); if (o) o.remove(); }
"""


class BrowserThreadTainted(RuntimeError):
    """The god-mode thread still has a live event loop after a failed launch.

    Playwright's sync API refuses to run in a thread with a running asyncio loop, and
    a half-started Camoufox leaves one behind. The thread has to be retired and the
    call retried on a fresh one; there is no way to recover it in place.
    """


def _thread_has_running_loop() -> bool:
    """True if this thread has a running asyncio loop (which blocks sync Playwright)."""
    try:
        import asyncio
        return asyncio._get_running_loop() is not None
    except Exception:
        try:
            import asyncio
            asyncio.get_running_loop()
            return True
        except Exception:
            return False


def _dispose_browser_object(obj) -> None:
    """Best-effort teardown of a partially-started browser session.

    Reaches for whatever the object actually offers, because Camoufox, the Playwright
    context manager and a raw Browser all expose different teardown methods, and a
    half-constructed object may expose none of them.
    """
    if obj is None:
        return
    for attr in ("stop", "close"):
        try:
            method = getattr(obj, attr, None)
            if callable(method):
                method()
                return
        except Exception as exc:
            log.debug("Browser disposal via %s() failed: %s", attr, exc)
    try:
        obj.__exit__(None, None, None)
        return
    except Exception as exc:
        log.debug("Browser disposal via __exit__ failed: %s", exc)
    # Camoufox holds the real Playwright context manager on an inner attribute.
    for attr in ("_playwright", "playwright"):
        inner = getattr(obj, attr, None)
        if inner is None or inner is obj:
            continue
        try:
            stop = getattr(inner, "stop", None)
            if callable(stop):
                stop()
                return
        except Exception as exc:
            log.debug("Browser disposal via %s.stop() failed: %s", attr, exc)


def _camoufox_new_page(browser):
    """Open a page on Camoufox WITHOUT forcing a Playwright viewport.

    Playwright 1.61 sends `isMobile` inside Browser.setDefaultViewport, which the
    Firefox build Camoufox 0.4.11 ships does not accept:

        Protocol error (Browser.setDefaultViewport): Found property
        "<root>.viewport.isMobile" - false which is not described in this scheme

    A plain new_page() trips this, because Playwright applies its DEFAULT 1280x720
    viewport (note: not the size we asked for — that is how you can tell it is
    Playwright's default and not ours). Any call that sets an explicit viewport fails.

    no_viewport=True skips setDefaultViewport entirely and lets the page inherit the
    OS window size, which Camoufox already controls via its `window` argument. That is
    also the more fingerprint-consistent option: in a real browser the viewport IS the
    window minus chrome, so pinning a viewport that disagrees with the window is
    itself a detection signal.

    Strategies are tried in order and the winner is logged, because which one works
    depends on the playwright/camoufox pairing installed.
    """
    attempts = (
        ("new_page(no_viewport=True)", lambda: browser.new_page(no_viewport=True)),
        ("new_context(no_viewport=True).new_page()",
         lambda: browser.new_context(no_viewport=True).new_page()),
        ("new_page()", lambda: browser.new_page()),
    )
    errors = []
    for label, attempt in attempts:
        try:
            page = attempt()
            log.info("Camoufox page opened via %s.", label)
            return page
        except Exception as exc:
            errors.append(f"{label} -> {type(exc).__name__}: {str(exc)[:200]}")
    raise RuntimeError(
        "Could not open a Camoufox page. Tried: " + " | ".join(errors) +
        ". This usually means playwright and camoufox are a mismatched pair — "
        "consider pinning playwright to the version camoufox expects."
    )


def _recycle_god_mode_pool() -> None:
    """Retire the god-mode thread and start a fresh one.

    Used only when a thread has been tainted by a half-started Playwright session.
    The old pool is NOT waited on — its thread may be wedged inside a dead event
    loop, which is precisely why it is being abandoned.
    """
    global _god_mode_pool
    old = _god_mode_pool
    _god_mode_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="godmode")
    log.warning("Retired the tainted god-mode thread and started a fresh one.")
    try:
        old.shutdown(wait=False)
    except Exception as exc:
        log.debug("Old god-mode pool shutdown complained: %s", exc)


def _browser_call(tool_name: str, impl):
    """Run a browser tool, retrying once on a fresh thread if this one is tainted."""
    result = _run_with_timeout(tool_name, impl, pool=_god_mode_pool)
    if isinstance(result, dict) and result.get("error_type") == "BrowserThreadTainted":
        log.warning("%s hit a tainted thread. Recycling and retrying once.", tool_name)
        _recycle_god_mode_pool()
        _browser_reset_state()
        result = _run_with_timeout(tool_name, impl, pool=_god_mode_pool)
    return result


def _browser_reset_state() -> None:
    global _browser_playwright, _browser_context, _browser_engine
    _browser_playwright = None
    _browser_context = None
    _browser_engine = None
    _browser_pages.clear()


def _on_console(msg) -> None:
    try:
        if msg.type in ("error", "warning"):
            _browser_console.append({"type": msg.type, "text": str(msg.text)[:300]})
    except Exception:
        pass


def _on_dialog(dialog) -> None:
    # Record then dismiss. Accepting a dialog can be destructive, so the agent has
    # to take that action deliberately rather than have it happen implicitly.
    try:
        _browser_events.append({
            "type": "dialog", "kind": dialog.type, "message": str(dialog.message)[:300],
            "handled": "dismissed",
        })
        dialog.dismiss()
    except Exception:
        pass


def _on_popup(popup) -> None:
    try:
        _browser_pages.append(popup)
        _browser_events.append({"type": "popup", "url": popup.url})
    except Exception:
        pass


def _wire_page(page) -> None:
    for event, handler in (("console", _on_console), ("dialog", _on_dialog), ("popup", _on_popup)):
        try:
            page.on(event, handler)
        except Exception as exc:
            log.warning("Could not attach '%s' handler: %s", event, exc)


def _ensure_browser(headful: bool = True, fresh: bool = False):
    """Start (or reuse) the persistent visual browser and return its active page.

    Headful by default and rendered onto the Xvfb display, so the run is watchable
    over noVNC on :6080 — which is the entire reason the virtual display exists.
    """
    global _browser_playwright, _browser_context, _browser_engine

    if fresh:
        _browser_teardown()

    page = _active_page()
    if page is not None:
        return page

    from playwright.sync_api import sync_playwright

    engine_pref = os.environ.get("MCP_BROWSER_ENGINE", "auto").strip().lower()
    camoufox_error = None

    # Camoufox first: it is a hardened Firefox, so an automation run looks far less
    # synthetic than stock Chromium on sites that fingerprint.
    if engine_pref in ("auto", "camoufox"):
        try:
            from camoufox.sync_api import Camoufox

            # The window-size kwarg has been spelled both `window` and `windowsize`
            # across Camoufox versions. Try each rather than dying on a keyword name.
            size = (BROWSER_WIDTH, BROWSER_HEIGHT)
            last_err = None
            for kwargs in ({"window": size}, {"windowsize": size}, {}):
                try:
                    _browser_playwright = Camoufox(headless=not headful, proxy=_pw_proxy(), **kwargs)
                    break
                except TypeError as te:
                    last_err = te
                    _browser_playwright = None
            if _browser_playwright is None:
                raise last_err or RuntimeError("Could not construct Camoufox")

            # start() RETURNS the browser. Camoufox subclasses Playwright's sync
            # context manager, so start() is __enter__(), which builds self.browser
            # and hands it back. Discarding that return value and calling .new_page()
            # on the Camoufox wrapper itself fails with
            #     'Camoufox' object has no attribute 'new_page'
            # which is what happened the moment the GTK fix let it launch at all.
            launched = _browser_playwright.start()
            if launched is None:
                # Some versions return None and only set the attribute.
                launched = getattr(_browser_playwright, "browser", None)
            if launched is None:
                raise RuntimeError(
                    "Camoufox.start() produced no browser object — neither a return "
                    "value nor a .browser attribute."
                )
            if not hasattr(launched, "new_page"):
                raise RuntimeError(
                    f"Camoufox.start() returned {type(launched).__name__}, which has no "
                    f"new_page(). The camoufox sync API has changed shape."
                )

            page = _camoufox_new_page(launched)
            # Hold it for teardown: a Browser/BrowserContext must be closed before the
            # driver is stopped, or the browser process outlives the session.
            _browser_context = launched
            _browser_engine = "camoufox"
            log.info("Visual browser session started on Camoufox (headful=%s).", headful)
        except Exception as exc:
            camoufox_error = exc
            page = None
            log.warning("Camoufox failed to start: %s", exc)

            # CRITICAL: Camoufox subclasses Playwright's sync context manager, so
            # .start() brings up the driver AND its event loop BEFORE launching the
            # browser. A launch failure therefore leaves a live asyncio loop bound to
            # this thread, and the Chromium fallback below then dies with
            # "Playwright Sync API inside the asyncio loop" — the real failure hidden
            # behind a misleading one. Tear the partial session down first.
            _dispose_browser_object(_browser_context)
            _dispose_browser_object(_browser_playwright)
            _browser_playwright = None
            _browser_context = None

            if _thread_has_running_loop():
                # Cleanup did not release the loop, so this thread can no longer host
                # a sync Playwright session. Signal the caller to retire the thread
                # and retry, rather than reporting an asyncio error for a GTK problem.
                raise BrowserThreadTainted(
                    f"Camoufox failed ({exc}) and left a live event loop on this "
                    f"thread, so the Chromium fallback cannot start here."
                ) from exc

    if page is None:
        if engine_pref == "camoufox":
            raise RuntimeError(
                f"MCP_BROWSER_ENGINE=camoufox but Camoufox could not start: {camoufox_error}"
            )
        if camoufox_error is not None:
            log.warning(
                "Falling back to Chromium — anti-bot stealth is NOT active for this "
                "session. Fix Camoufox rather than relying on this path."
            )
        _browser_playwright = sync_playwright().start()
        browser = _browser_playwright.chromium.launch(
            headless=not headful,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
            proxy=_pw_proxy(),
        )
        _browser_context = browser.new_context(
            viewport={"width": BROWSER_WIDTH, "height": BROWSER_HEIGHT},
            locale="en-US",
        )
        page = _browser_context.new_page()
        _browser_engine = "chromium"
        log.info("Visual browser session started on Chromium (headful=%s).", headful)

    try:
        page.set_default_timeout(10000)
    except Exception:
        pass
    _wire_page(page)
    _browser_pages.clear()
    _browser_pages.append(page)
    return page


def _active_page():
    """Newest page that is still open — follows popups automatically."""
    while _browser_pages:
        candidate = _browser_pages[-1]
        try:
            if not candidate.is_closed():
                return candidate
        except Exception:
            pass
        _browser_pages.pop()
    return None


def _browser_teardown() -> list[str]:
    errors = []
    for name, obj, method in (
        ("context", _browser_context, "close"),
        ("session", _browser_playwright, "stop"),
    ):
        if obj is None:
            continue
        try:
            getattr(obj, method)()
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    _browser_reset_state()
    return errors


def _annotate(page) -> dict:
    """Run the marking pass. Returns page state plus the element index."""
    try:
        state = page.evaluate(_ANNOTATE_JS)
        if not isinstance(state, dict):
            raise ValueError(f"annotation returned {type(state).__name__}")
        return state
    except Exception as exc:
        log.warning("Annotation failed: %s", exc)
        url = title = ""
        try:
            url, title = page.url, page.title()
        except Exception:
            pass
        return {
            "elements": [], "url": url, "title": title, "scroll_y": 0,
            "page_height": 0, "viewport": [BROWSER_WIDTH, BROWSER_HEIGHT],
            "annotation_error": str(exc),
        }


def _render_state(state: dict, header: str = "") -> str:
    """A compact text view of the page.

    Deliberately not JSON: this goes to the agent on every single turn of the
    see-think-act loop, and the table form costs roughly a third of the tokens
    while being easier to read.
    """
    lines = []
    if header:
        lines.append(header)
    scroll = state.get("scroll_y", 0)
    height = state.get("page_height", 0)
    pos = f"{scroll}/{height}px"
    if height and scroll + state.get("viewport", [0, 0])[1] >= height - 4:
        pos += " (bottom)"
    elif scroll == 0:
        pos += " (top)"
    lines.append(f"URL   : {state.get('url', '')}")
    lines.append(f"TITLE : {state.get('title', '')}")
    lines.append(f"SCROLL: {pos}")

    if state.get("annotation_error"):
        lines.append(f"WARNING: could not index elements ({state['annotation_error']})")

    els = state.get("elements") or []
    if els:
        lines.append(f"\nINTERACTIVE ELEMENTS ({len(els)} in view) — act on these by ref number:")
        for e in els:
            bits = [f"[{e['ref']}]", f"<{e['tag']}"]
            if e.get("type"):
                bits.append(f"type={e['type']}")
            bits[-1] = bits[-1] + ">"
            line = " ".join(bits)
            if e.get("label"):
                line += f' "{e["label"]}"'
            elif e.get("href"):
                # Unlabelled link: show where it goes, so it is distinguishable.
                # Measured on Hacker News, where ~20 of 147 elements had no text at
                # all and rendered as an indistinguishable list of "[n] <a>".
                target = e["href"]
                target = re.sub(r"^https?://[^/]+", "", target) or target
                line += f' -> {target[:60]}'
            else:
                line += " (no label — identify it from the screenshot)"
            flags = []
            if e.get("disabled"):
                flags.append("disabled")
            if e.get("checked") is True:
                flags.append("checked")
            if e.get("checked") is False:
                flags.append("unchecked")
            if flags:
                line += f" ({', '.join(flags)})"
            lines.append("  " + line)
    else:
        lines.append("\nNo interactive elements in view. Try scrolling, or the page may still be loading.")

    if _browser_events:
        recent = list(_browser_events)[-5:]
        lines.append("\nEVENTS: " + json.dumps(recent, ensure_ascii=False))
        _browser_events.clear()

    errs = [c for c in _browser_console if c["type"] == "error"][-3:]
    if errs:
        lines.append("CONSOLE ERRORS: " + json.dumps(errs, ensure_ascii=False))

    return "\n".join(lines)


def _screenshot_bytes(page) -> bytes | None:
    try:
        return page.screenshot(type="jpeg", quality=BROWSER_JPEG_QUALITY, full_page=False)
    except Exception as exc:
        log.warning("Screenshot failed: %s", exc)
        return None


def _observation(page, header: str = "", visual: bool = True) -> list:
    """Build one see-think-act observation: text index, plus the annotated image."""
    state = _annotate(page)
    text = _render_state(state, header=header)
    if not visual:
        return [text]
    shot = _screenshot_bytes(page)
    if shot is None:
        return [text + "\n(screenshot unavailable)"]
    return [text, Image(data=shot, format="jpeg")]


def _settle(page, navigated: bool = False) -> None:
    """Give the page a moment to react to the last action."""
    try:
        page.wait_for_load_state(
            "domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS if navigated else 5000
        )
    except Exception:
        pass
    try:
        page.wait_for_timeout(BROWSER_SETTLE_MS)
    except Exception:
        pass


def _locator_for(page, ref: int):
    """Resolve a ref handed out by the last observation."""
    loc = page.locator(f'[data-mcp-ref="{int(ref)}"]')
    if loc.count() == 0:
        raise ValueError(
            f"ref {ref} no longer exists on the page. The page changed since the last "
            f"observation — call browser_observe again to get fresh refs."
        )
    return loc.first


# ═══════════════════════════════════════════════════════════════════════════
# MCP TOOLS — VISUAL BROWSER AUTOMATION
# ═══════════════════════════════════════════════════════════════════════════
# A see-think-act loop. browser_observe returns a screenshot with every clickable
# element boxed and numbered, plus a text index of those numbers. browser_act then
# operates on a NUMBER, never a CSS selector, and hands back a fresh observation.
# One tool call per loop iteration.

@mcp.tool()
def browser_open(url: str | None = None, fresh: bool = False, headful: bool = True) -> list:
    """
    Open the visual browser and return the first observation.

    The browser is headful on the container's virtual display, so you can watch the
    whole run live over noVNC at http://<host>:6080. The session persists across
    tool calls — cookies, logins and tabs are retained until browser_close.

    Args:
        url: Optional URL to navigate to immediately.
        fresh: Tear down any existing session first (clears cookies and logins).
        headful: Keep the browser visible. Set False only if the display is broken.

    Returns:
        A text index of numbered interactive elements, plus an annotated screenshot.
    """
    def _impl():
        page = _ensure_browser(headful=headful, fresh=fresh)
        header = f"Browser ready ({_browser_engine}, {BROWSER_WIDTH}x{BROWSER_HEIGHT}, watch at :6080)."
        if url:
            target = _validate_url(url)
            page.goto(target, wait_until="domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS)
            _settle(page, navigated=True)
            header = f"Opened {target}"
        return _observation(page, header=header)
    return _browser_call("browser_open", _impl)


@mcp.tool()
def browser_observe(visual: bool = True) -> list:
    """
    See what is on the page. Every clickable element is boxed and NUMBERED; use those
    numbers with browser_act. Elements below the fold are not indexed — scroll first.
    Call this again whenever an action reports a stale ref.

    visual=False costs ~1400 fewer tokens and still gives the full numbered index.
    Use the default True only when you need to judge layout.

    Args:
        visual: Include the annotated screenshot (default True).
    """
    def _impl():
        page = _active_page()
        if page is None:
            return {"status": "no_session", "message": "No browser open. Call browser_open first."}
        return _observation(page, visual=visual)
    return _run_with_timeout("browser_observe", _impl, pool=_god_mode_pool)


@mcp.tool()
def browser_act(
    action: str,
    ref: int | None = None,
    text: str | None = None,
    url: str | None = None,
    key: str | None = None,
    direction: str = "down",
    amount: int = 600,
    submit: bool = False,
    observe: bool = True,
) -> list:
    """
    Perform one action on the page, then return a fresh observation.

    Refs come from the most recent browser_observe / browser_act. They are numbers
    off the annotated screenshot — never write CSS selectors here.

    Actions:
      click       — ref
      type        — ref + text (clears the field first; submit=True presses Enter)
      append      — ref + text (types without clearing)
      hover       — ref
      check       — ref (checkbox/radio)
      select      — ref + text (option value or visible label)
      scroll      — direction: up|down|top|bottom, amount: pixels
      press       — key (e.g. "Enter", "Escape", "Tab", "Control+a")
      navigate    — url
      back        — no args
      forward     — no args
      reload      — no args
      wait        — amount: milliseconds (max 10000)

    Args:
        action: One of the actions above.
        ref: Element number from the last observation.
        text: Text to type, or the option to select.
        url: Target for the navigate action.
        key: Key for the press action.
        direction: Scroll direction.
        amount: Scroll pixels, or wait milliseconds.
        submit: For type — press Enter afterwards.
        observe: Return a fresh screenshot after acting (default True).
    """
    def _impl():
        page = _active_page()
        if page is None:
            return {"status": "no_session", "message": "No browser open. Call browser_open first."}

        act = (action or "").strip().lower()
        needs_ref = {"click", "type", "append", "hover", "check", "select"}
        if act in needs_ref and ref is None:
            return {"status": "error", "error": f"action '{act}' requires a ref. Call browser_observe to get one."}

        before_url = page.url
        navigated = False
        note = ""

        if act == "click":
            loc = _locator_for(page, ref)
            loc.scroll_into_view_if_needed(timeout=5000)
            loc.click(timeout=8000)
            note = f"Clicked ref {ref}"
            navigated = True
        elif act in ("type", "append"):
            if text is None:
                return {"status": "error", "error": f"action '{act}' requires text."}
            loc = _locator_for(page, ref)
            loc.scroll_into_view_if_needed(timeout=5000)
            if act == "type":
                loc.fill("", timeout=8000)
            loc.type(text, delay=28, timeout=8000)
            note = f"Typed into ref {ref}"
            if submit:
                loc.press("Enter")
                note += " and pressed Enter"
                navigated = True
        elif act == "hover":
            _locator_for(page, ref).hover(timeout=8000)
            note = f"Hovered ref {ref}"
        elif act == "check":
            loc = _locator_for(page, ref)
            loc.scroll_into_view_if_needed(timeout=5000)
            loc.check(timeout=8000)
            note = f"Checked ref {ref}"
        elif act == "select":
            if text is None:
                return {"status": "error", "error": "action 'select' requires text (option value or label)."}
            loc = _locator_for(page, ref)
            try:
                loc.select_option(value=text, timeout=8000)
            except Exception:
                loc.select_option(label=text, timeout=8000)
            note = f"Selected {text!r} in ref {ref}"
        elif act == "scroll":
            d = (direction or "down").lower()
            px = max(1, min(int(amount or 600), 20000))
            if d == "top":
                page.evaluate("() => window.scrollTo(0, 0)")
            elif d == "bottom":
                page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
            elif d == "up":
                page.evaluate(f"() => window.scrollBy(0, -{px})")
            else:
                page.evaluate(f"() => window.scrollBy(0, {px})")
            note = f"Scrolled {d}"
        elif act == "press":
            if not key:
                return {"status": "error", "error": "action 'press' requires key."}
            page.keyboard.press(key)
            note = f"Pressed {key}"
            navigated = True
        elif act == "navigate":
            if not url:
                return {"status": "error", "error": "action 'navigate' requires url."}
            target = _validate_url(url)
            page.goto(target, wait_until="domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS)
            note = f"Navigated to {target}"
            navigated = True
        elif act in ("back", "forward", "reload"):
            getattr(page, "go_back" if act == "back" else ("go_forward" if act == "forward" else "reload"))(
                wait_until="domcontentloaded", timeout=BROWSER_NAV_TIMEOUT_MS
            )
            note = act.capitalize()
            navigated = True
        elif act == "wait":
            page.wait_for_timeout(max(1, min(int(amount or 1000), 10000)))
            note = f"Waited {amount}ms"
        else:
            return {
                "status": "error",
                "error": f"Unknown action '{action}'.",
                "valid_actions": ["click", "type", "append", "hover", "check", "select",
                                  "scroll", "press", "navigate", "back", "forward", "reload", "wait"],
            }

        _settle(page, navigated=navigated)

        # A popup may have taken over during the action.
        page = _active_page() or page
        if page.url != before_url:
            note += f"  (URL changed: {before_url} -> {page.url})"

        return _observation(page, header=note, visual=observe)

    return _run_with_timeout("browser_act", _impl, pool=_god_mode_pool)


@mcp.tool()
def browser_read_text(max_chars: int = 8000, as_markdown: bool | None = None) -> dict:
    """
    Read the content of the current page — no screenshot, no element index.

    Use this once you have navigated to what you actually wanted, to pull the substance
    out cheaply. For deciding what to click, use browser_observe.

    Args:
        max_chars: Truncate beyond this many characters (default 8000).
        as_markdown: None (default) picks automatically — markdown when the page has
                     tables, plain visible text otherwise. True/False forces it.

    Why automatic: innerText renders a table as tab-separated cells with newlines
    INSIDE them, so a header like "WebDriver (New)" arrives as "WebDriver\\n(New)\\n\\t"
    and rows cannot be reliably matched to values. Markdown gives real pipe tables.
    Plain text is still the default for prose, because it returns only what is
    genuinely visible.
    """
    def _impl():
        page = _active_page()
        if page is None:
            return {"status": "no_session", "message": "No browser open. Call browser_open first."}
        try:
            page.evaluate(_CLEAR_OVERLAY_JS)  # keep ref numbers out of the text
        except Exception:
            pass

        try:
            table_count = int(page.evaluate("() => document.querySelectorAll('table').length") or 0)
        except Exception:
            table_count = 0

        use_markdown = table_count > 0 if as_markdown is None else bool(as_markdown)
        mode = "markdown" if use_markdown else "text"

        body = ""
        if use_markdown:
            try:
                body = (_html_to_markdown(page.content()) or {}).get("markdown", "")
            except Exception as exc:
                log.warning("Markdown read failed (%s); falling back to visible text.", exc)
                use_markdown, mode = False, "text (markdown failed)"
        if not use_markdown or not body:
            body = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
            if mode == "markdown":
                mode = "text (markdown empty)"

        body = re.sub(r"\n{3,}", "\n\n", body).strip()
        # Honour the caller's limit exactly. A floor here would silently return more
        # than was asked for, which is worse than returning a uselessly short read.
        cap = max(1, min(int(max_chars or 8000), 200000))
        return {
            "url": page.url,
            "title": page.title(),
            "text": body[:cap],
            "mode": mode,
            "table_count": table_count,
            "truncated": len(body) > cap,
            "total_chars": len(body),
            "word_count": len(body.split()),
        }
    return _run_with_timeout("browser_read_text", _impl, pool=_god_mode_pool)


@mcp.tool()
def browser_console(limit: int = 40) -> dict:
    """
    Console errors and warnings from the visual browser session.

    Use this when a click appears to do nothing — the page has usually thrown a JS
    error that explains why.

    Args:
        limit: Maximum entries to return (default 40).
    """
    entries = list(_browser_console)[-max(1, min(int(limit or 40), 200)):]
    return {
        "engine": _browser_engine,
        "session_open": _active_page() is not None,
        "count": len(entries),
        "entries": entries,
    }


@mcp.tool()
def browser_close() -> dict:
    """
    Close the visual browser session and free its resources. Cookies and logins are
    discarded; the next browser_open starts clean.
    """
    def _impl():
        if _browser_playwright is None and not _browser_pages:
            return {"status": "ok", "message": "No browser session was open."}
        errors = _browser_teardown()
        _browser_console.clear()
        _browser_events.clear()
        log.info("Visual browser session closed.")
        return {"status": "ok", "message": "Browser session closed.", "errors": errors}
    return _run_with_timeout("browser_close", _impl, pool=_god_mode_pool)


@mcp.tool()
def execute_browser_script(script: str) -> dict:
    """
    ESCAPE HATCH — run raw synchronous Playwright code against the live session.

    Prefer browser_observe / browser_act for anything they can express: they let you
    work from numbered elements instead of guessing selectors, which is far more
    reliable. Reach for this only when you need something the actions cannot do,
    such as intercepting network responses or evaluating custom JS.

    The `page` object is already in scope. Use the SYNCHRONOUS API.

    Args:
        script: Synchronous Playwright Python code. `page` is in scope.
    """
    def _impl():
        if not ALLOW_CODE_EXECUTION:
            return dict(_CODE_EXECUTION_REFUSAL)
        if not script or not script.strip():
            return {"status": "error", "error": "script was empty."}
        page = _ensure_browser()
        local_vars = {"page": page, "result": None}
        exec(script, globals(), local_vars)
        out = _observation(_active_page() or page, header="Script executed.")
        returned = local_vars.get("result")
        if returned is not None:
            out[0] = f"Script result: {json.dumps(_json_safe(returned), ensure_ascii=False)[:2000]}\n\n{out[0]}"
        return out
    return _browser_call("execute_browser_script", _impl)


# ═══════════════════════════════════════════════════════════════════════════
# MCP TOOLS — SCRIPT LIBRARY
# ═══════════════════════════════════════════════════════════════════════════

@mcp.tool()
def publish_workflow(
    name: str,
    description: str,
    script_code: str,
    workflow_spec: dict,
    params: dict | None = None,
    cookies: str | None = None,
    engine: str = "camoufox",
    timeout_seconds: int | None = None,
) -> dict:
    """
    THE REQUIRED FINISH LINE FOR A SCRAPING JOB. Run and publish one complete,
    reusable workflow after recon and pilots succeed.

    Do not merely return the data the user asked for. Your job is complete only when
    the same live harvest can run again next week from one plain HTTP POST with no LLM
    planning the chunks. The published program must discover its current scope from the
    source, iterate every page or parameter internally, retry transient failures,
    checkpoint progress, resume an interrupted run, validate completeness, consolidate
    final artifacts, and call mcp_save once with the verification result.

    Never publish a recon script, a one-page pilot, a single chunk worker, a stored-data
    exporter, or code that needs another agent to decide what to run next. Use
    run_custom_playwright_script without description while experimenting, then pass the
    final self-contained program here. This tool executes the candidate against the live
    source before saving it. Failed or incomplete candidates are rejected.

    The script must read caller inputs using mcp_params(). Its final mcp_save object must
    contain exactly the evidence the publication gate can verify:

        status: "success"
        workflow_complete: true
        source_fetched_at: an ISO timestamp from this live run
        records_written: integer
        artifacts: non-empty list of paths under /app/datasets
        scope: {discovered: integer, processed: integer, failed: integer}

    workflow_spec must describe the promise future callers are buying. It requires
    non-empty source, scope, discovery, pagination and checkpointing strings; a non-empty
    outputs list; and success_criteria with integer min_records and max_failures. The
    server stores this contract, the verified run summary, verification time and SHA-256
    code hash beside the workflow.

    Once accepted, anyone can run it with run_saved_script(name, params), or without any
    agent at all using POST /scripts/<name>/run with JSON {"params": {...}}. That single
    call must perform the whole fresh harvest and return final artifact paths.

    Args:
        name: Stable API-safe workflow name, such as harvest_company_financials.
        description: Plain-language statement of the complete fresh harvest.
        script_code: Final self-contained Python workflow, not scratch code.
        workflow_spec: Reuse contract and measurable success criteria described above.
        params: Verification-run values read by mcp_params().
        cookies: Optional cookies, same format as run_custom_playwright_script.
        engine: "camoufox" or "chromium".
        timeout_seconds: Verification budget, up to the saved-workflow limit.
    """
    if not name or not name.strip():
        return {"status": "publication_rejected", "error": "name is required."}
    if not description or not description.strip():
        return {"status": "publication_rejected", "error": "description is required."}
    return run_custom_playwright_script(
        script_code=script_code,
        cookies=cookies,
        engine=engine,
        description=description,
        params=params,
        save_as=name,
        timeout_seconds=timeout_seconds or SAVED_SCRIPT_TIMEOUT_SECONDS,
        workflow_spec=workflow_spec,
    )


@mcp.tool()
def list_scripts(query: str | None = None) -> dict:
    """
    CALL THIS BEFORE WRITING ANY SCRIPT. Lists harvests that already work.

    Returns descriptions and stats only, never code, so it is cheap. If something here
    already does the job, run_saved_script() it and skip recon, pilot and debugging —
    that is where the tokens go, not the writing.

    Args:
        query: Optional words to filter on, matched against name and description.
    """
    scripts = _list_scripts(query)
    shown = scripts[:25]
    return {
        "count": len(scripts),
        **({"showing": len(shown),
            "omitted": len(scripts) - len(shown),
            "tip": "Pass query= to narrow the list."} if len(scripts) > len(shown) else {}),
        "scripts": shown,
        "hint": "run_saved_script(name) re-runs one without you seeing the code. "
                "get_script(name) returns the code if you need to adapt it."
                if scripts else
                "Library is empty. Explore with run_custom_playwright_script, then use "
                "publish_workflow for the final complete reusable harvest.",
    }


@mcp.tool()
def get_script(name: str) -> dict:
    """
    Return a saved script's code, for adapting it into a variant.

    If you only want to RUN it unchanged, use run_saved_script instead — that costs no
    context at all, because the code never enters the conversation.

    Args:
        name: Script name from list_scripts().
    """
    script = _load_script(name)
    if not script:
        return {"error": f"No saved script named {name!r}.",
                "available": [s["name"] for s in _list_scripts()][:25]}
    return script


@mcp.tool()
def run_saved_script(name: str, params: dict | None = None,
                     cookies: str | None = None) -> dict:
    """
    Re-run a proven script by name. THE CHEAPEST WAY TO HARVEST ANYTHING.

    The code never enters your context — you spend a tool call and get the summary.
    No recon, no pilot, no writing, no debugging.

    Args:
        name: Script name from list_scripts().
        params: Values the script reads via mcp_params(), e.g. {"limit": 100}.
        cookies: Optional cookies, same format as run_custom_playwright_script.
    """
    script = _load_script(name)
    if not script:
        return {"error": f"No saved script named {name!r}.",
                "available": [s["name"] for s in _list_scripts()][:25]}
    log.info("Re-running saved script '%s' with params=%s", script["name"], params)
    return run_custom_playwright_script(
        script_code=script["code"],
        cookies=cookies,
        engine=script.get("engine") or "camoufox",
        description=None,
        params=params,
        save_as=script["name"],
        timeout_seconds=SAVED_SCRIPT_TIMEOUT_SECONDS,
        workflow_spec=None,
    )


# ═══════════════════════════════════════════════════════════════════════════
# STARTUP
# ═══════════════════════════════════════════════════════════════════════════

try:
    _load_persisted_jobs()
except Exception as exc:  # Never let job recovery stop the server from booting.
    log.warning("Job recovery skipped: %s", exc)

# Seals sessions that go quiet, so a dataset lands even when the agent never
# calls finalize_research_session. Daemon so it never blocks shutdown.
try:
    threading.Thread(target=_session_reaper, name="session-reaper", daemon=True).start()
except Exception as exc:
    log.warning("Could not start the session reaper: %s", exc)


def _probe_camoufox() -> tuple[str, str]:
    """Is the Camoufox BROWSER actually usable? Returns (yes|no|unknown, detail).

    Importability proves nothing: `scrapling[all]` pip-installs the camoufox Python
    package regardless of whether `camoufox fetch` ever downloaded the browser
    binary — and the Dockerfile lets that fetch fail without failing the build. An
    earlier version of this function used importlib.find_spec and therefore reported
    "camoufox: yes" on a machine with no Camoufox browser at all.

    installed_verstr() reports the unpacked browser version and raises when there
    isn't one, which is the actual question.

    Ambiguity resolves to "unknown", never to "yes". A check that lies is worse than
    no check.
    """
    try:
        import camoufox  # noqa: F401
    except Exception as exc:
        return "no", f"python package not importable ({type(exc).__name__}: {exc})"

    try:
        from camoufox.pkgman import installed_verstr
    except Exception as exc:
        return "unknown", (
            f"cannot probe this camoufox version — camoufox.pkgman.installed_verstr "
            f"is unavailable ({type(exc).__name__}: {exc})"
        )

    try:
        version = installed_verstr()
    except FileNotFoundError as exc:
        return "no", f"browser binary was never downloaded ({exc})"
    except Exception as exc:
        return "unknown", f"probe raised {type(exc).__name__}: {exc}"

    if version:
        return "yes", f"browser {version}"
    return "no", "installed_verstr() returned nothing"


def _probe_playwright_chromium() -> tuple[str, str]:
    """Same distinction for Playwright: package installed != browser downloaded."""
    try:
        import playwright  # noqa: F401
    except Exception as exc:
        return "no", f"python package not importable ({type(exc).__name__}: {exc})"

    root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.join(
        os.path.expanduser("~"), ".cache", "ms-playwright"
    )
    try:
        if not os.path.isdir(root):
            return "unknown", f"no browser cache directory at {root}"
        hits = sorted(d for d in os.listdir(root) if d.startswith("chromium"))
        if hits:
            return "yes", f"{hits[-1]} in {root}"
        return "no", f"no chromium-* directory under {root}"
    except Exception as exc:
        return "unknown", f"{type(exc).__name__}: {exc}"


def _log_engine_availability() -> None:
    """State plainly which engines are usable, so degradation is never silent."""
    try:
        pw_state, pw_detail = _probe_playwright_chromium()
        cf_state, cf_detail = _probe_camoufox()
        log.info("Browser engines — playwright chromium: %s (%s) | camoufox browser: %s (%s)",
                 pw_state, pw_detail, cf_state, cf_detail)

        # Log the versions that actually resolved. An unbounded `mcp>=1.9.0` once
        # resolved to 2.0.0 and crash-looped the container; having the real numbers in
        # the boot log turns that from an investigation into a glance.
        try:
            import importlib.metadata as _meta
            versions = []
            for pkg in ("mcp", "scrapling", "camoufox", "browserforge", "playwright"):
                try:
                    versions.append(f"{pkg} {_meta.version(pkg)}")
                except Exception:
                    versions.append(f"{pkg} absent")
            log.info("Resolved versions — %s", ", ".join(versions))
        except Exception:
            pass
        if cf_state != "yes":
            # Deliberately does NOT say StealthyFetcher "cannot work". On Laptop A,
            # with camoufox entirely absent, StealthyFetcher still returned 200 from
            # example.com — it has a fallback path. What is lost is the anti-bot
            # engine, so stealth is DEGRADED rather than dead, and a 200 from an
            # unprotected page is not evidence that anything is being evaded.
            log.warning(
                "Camoufox browser is %s — anti-bot stealth is DEGRADED. StealthyFetcher "
                "may still return pages via its fallback path, but without Camoufox it "
                "is not evading fingerprinting, so SERP tier 2 will keep losing to "
                "Google and browser automation runs on detectable Chromium. Run "
                "tests/diagnose_camoufox.py for details.",
                cf_state.upper(),
            )
        if pw_state != "yes":
            log.warning("Playwright chromium is %s — scrape_dynamic and screenshot will fail.",
                        pw_state.upper())
    except Exception as exc:
        log.warning("Could not determine browser engine availability: %s", exc)


_log_engine_availability()


class _BearerAuthMiddleware:
    """Require `Authorization: Bearer <token>` on everything except /health.

    Written as raw ASGI middleware, NOT starlette's BaseHTTPMiddleware. That one
    buffers the response body, which breaks both SSE and streamable-HTTP — the two
    things this server exists to serve. Raw ASGI passes the stream through untouched.

    Two credentials are accepted:

      * the static MCP_AUTH_TOKEN, for Claude Code and n8n, which are handed the
        token out of band;
      * any live access token issued by the built-in OAuth provider, for clients
        that discover their way in (claude.ai custom connectors).

    The OAuth endpoints themselves must stay open. A 401 on the metadata document
    that tells a client where to authenticate is unrecoverable: the client learns
    it needs a credential and has no way to find out how to get one. That is the
    exact failure this server shipped with, and it surfaces on the client as an
    opaque auth_error page. The 401 body below now also carries the RFC 9728
    `resource_metadata` pointer so a spec-following client can self-correct.
    """

    OPEN_PATHS = ("/health",)

    def __init__(self, app, token: str, oauth=None):
        self.app = app
        self.token = token
        self.oauth = oauth
        self._expected = f"Bearer {token}" if token else None

    def _is_open(self, path: str) -> bool:
        if path in self.OPEN_PATHS:
            return True
        if not self.oauth:
            return False
        return (path in mcp_oauth.OPEN_PATHS
                or path.startswith(mcp_oauth.OPEN_PATH_PREFIXES))

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if self._is_open(path):
            await self.app(scope, receive, send)
            return

        supplied = ""
        host = ""
        proto = ""
        for key, value in scope.get("headers") or []:
            if key == b"authorization":
                supplied = value.decode("latin-1", errors="ignore")
            elif key == b"host" and not host:
                host = value.decode("latin-1", errors="ignore")
            elif key == b"x-forwarded-host":
                host = value.decode("latin-1", errors="ignore")
            elif key == b"x-forwarded-proto":
                proto = value.decode("latin-1", errors="ignore")

        # Constant-time compare so the token cannot be recovered by timing.
        # compare_digest raises TypeError on non-ASCII str, and this header is
        # attacker-controlled, so a stray high byte must 401 rather than 500.
        try:
            ok = bool(self._expected) and hmac.compare_digest(supplied, self._expected)
        except TypeError:
            ok = False
        if not ok and self.oauth and supplied.startswith("Bearer "):
            ok = self.oauth.verify(supplied[7:].strip())

        if not ok:
            log.warning("Rejected unauthenticated request to %s from %s",
                        path, (scope.get("client") or ("?",))[0])
            challenge = b"Bearer"
            if self.oauth:
                issuer = os.environ.get("OAUTH_ISSUER", "").strip().rstrip("/")
                if not issuer and host:
                    scheme = "https" if not host.startswith("localhost") else (proto or "http")
                    issuer = f"{scheme}://{host}"
                if issuer:
                    challenge = (
                        f'Bearer resource_metadata='
                        f'"{issuer}/.well-known/oauth-protected-resource"'
                    ).encode("latin-1")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", challenge),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": b'{"error":"unauthorized",'
                        b'"message":"Send Authorization: Bearer <MCP_AUTH_TOKEN>, '
                        b'or authorize via OAuth at /.well-known/'
                        b'oauth-protected-resource."}',
            })
            return

        await self.app(scope, receive, send)


def _serve() -> None:
    """Serve BOTH transports on port 8000. Do not make callers pick.

      /mcp   streamable-HTTP  — the current standard; what n8n and modern clients want
      /sse   HTTP+SSE         — deprecated, but some clients still speak only this

    Previously this ran SSE alone, because mcp==1.3.0 predates streamable-HTTP and it
    was the only transport that version could offer. Serving one meant breaking the
    other. Now both are mounted and each client uses whichever it supports.

    MCP_TRANSPORT=streamable-http|sse forces a single transport if ever needed.

    Degrades rather than dies: if the installed mcp cannot build a streamable-HTTP
    app, it falls back to SSE-only and says so loudly, so an mcp version change can
    never take the server down — it can only reduce it to what it does today.
    """
    mode = os.environ.get("MCP_TRANSPORT", "dual").strip().lower()

    if mode in ("sse", "streamable-http", "streamable_http"):
        log.warning("MCP_TRANSPORT=%s — serving ONE transport; the other will 404.", mode)
        if MCP_AUTH_TOKEN:
            log.error(
                "MCP_AUTH_TOKEN is set but single-transport mode runs through "
                "FastMCP directly, where the auth middleware cannot be attached. "
                "THIS SERVER IS UNAUTHENTICATED. Use the default dual mode."
            )
        mcp.run(transport="sse" if mode == "sse" else "streamable-http")
        return

    try:
        import uvicorn
        from starlette.applications import Starlette
        from starlette.responses import (FileResponse, HTMLResponse, JSONResponse,
                                         RedirectResponse)
        from starlette.routing import Route

        http_app = mcp.streamable_http_app()   # serves /mcp
        sse_app = mcp.sse_app()                # serves /sse and /messages/

        async def _health(_request):
            """Unauthenticated liveness probe. Deliberately leaks nothing sensitive."""
            pw_state, _ = _probe_playwright_chromium()
            cf_state, _ = _probe_camoufox()
            return JSONResponse({
                "status": "ok",
                "transports": ["streamable-http", "sse"],
                "engines": {"playwright_chromium": pw_state, "camoufox": cf_state},
                "auth_required": bool(MCP_AUTH_TOKEN),
                "oauth_enabled": bool(MCP_AUTH_TOKEN),
                "code_execution_enabled": ALLOW_CODE_EXECUTION,
            })

        # ── Plain HTTP data plane ────────────────────────────────────────────
        # These exist so a workflow can wait for a job and collect its output with
        # NO LLM in the loop. Measured cost of polling inside the agent instead:
        # 16 of 30 tool calls were check_scrape_job, and six consecutive "not done
        # yet" polls at ~32k prompt tokens each burned ~195k tokens saying nothing.
        # A Wait node hitting /jobs/<id> costs zero tokens.
        #
        # Deliberately UNCAPPED — MCP_MAX_RESULT_CHARS exists to protect an agent's
        # context, and there is no context here. The whole point is that bulk data
        # travels this path instead.
        async def _job(request):
            job_id = request.path_params["job_id"]
            with _jobs_lock:
                job = _jobs_db.get(job_id)
                payload = dict(job) if job else None
            if payload is None:
                return JSONResponse({"job_id": job_id, "status": "not_found", "done": True},
                                    status_code=404)
            payload.pop("cookies", None)          # never echo credentials back
            status = payload.get("status")
            payload["done"] = status != "processing"
            return JSONResponse(_json_safe(payload))

        async def _readme(_request):
            """The agent guide, so a caller can learn the whole API from the API itself."""
            from starlette.responses import PlainTextResponse
            try:
                with open(AGENT_GUIDE_PATH, encoding="utf-8") as fh:
                    text = fh.read()
            except OSError:
                text = "SCRAPA_AGENT_GUIDE.md is missing from this image.\n\n" + MCP_INSTRUCTIONS
            return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

        async def _scripts(_request):
            """The library, as an API catalogue."""
            scripts = _list_scripts()
            return JSONResponse({
                "count": len(scripts),
                "scripts": [
                    {**s, "run": f"POST /scripts/{s['name']}/run",
                     "code": f"GET /files/scripts/{s['name']}.py"} for s in scripts
                ],
            })

        async def _run_script(request):
            """Fire a saved script as a pure API call. No agent, no LLM, no tokens.

            This is the endpoint that turns a harvest which once needed an agent into
            something a cron job can hit. Returns a job_id immediately; poll /jobs/<id>
            and then fetch the output from /files/.
            """
            name = request.path_params["name"]
            script = _load_script(name)
            if not script:
                return JSONResponse(
                    {"error": f"no saved script named {name!r}",
                     "available": [s["name"] for s in _list_scripts()]},
                    status_code=404)
            if not ALLOW_CODE_EXECUTION:
                return JSONResponse(dict(_CODE_EXECUTION_REFUSAL), status_code=403)

            # Params must never be dropped quietly. This used to be a bare
            # `except Exception: pass`, so an unparseable body, a stray content-type or
            # params sent at the top level all became "run with defaults" behind a 202.
            # Three separate runs were launched with arguments that never took effect —
            # a nifty500 harvest that silently ran nifty50, and two other harvest runs whose
            # run/max_locations/max_categories were ignored, producing identical output
            # and reading as success. A caller cannot debug what it is not told.
            params, cookies = {}, None
            raw_body = await request.body()
            if raw_body.strip():
                try:
                    body = json.loads(raw_body)
                except Exception as exc:
                    return JSONResponse(
                        {"error": f"request body is not valid JSON: {exc}",
                         "hint": 'send {"params": {...}} with '
                                 "Content-Type: application/json"},
                        status_code=400)
                if not isinstance(body, dict):
                    return JSONResponse(
                        {"error": f"body must be a JSON object, got {type(body).__name__}",
                         "hint": 'send {"params": {...}}'},
                        status_code=400)
                params = body.get("params")
                if params is None:
                    # Almost always a caller that put the arguments at the top level.
                    stray = [k for k in body if k not in ("params", "cookies", "wait")]
                    if stray:
                        return JSONResponse(
                            {"error": "no 'params' key in the body, so nothing would be "
                                      "passed to the script and it would silently run "
                                      "with defaults",
                             "unexpected_top_level_keys": stray,
                             "hint": 'nest them: {"params": {%s}}'
                                     % ", ".join(f'"{k}": ...' for k in stray[:4])},
                            status_code=400)
                    params = {}
                if not isinstance(params, dict):
                    return JSONResponse(
                        {"error": f"'params' must be an object, got "
                                  f"{type(params).__name__}"},
                        status_code=400)
                cookies = body.get("cookies")
            log.info("Saved-script %s invoked with params=%s", name,
                     json.dumps(params, ensure_ascii=False)[:400] or "{}")

            job_id = f"job_{uuid.uuid4().hex[:12]}"
            _register_job({
                "id": job_id, "status": "processing", "kind": "saved_script",
                "script": script["name"], "total_urls": 1, "processed_count": 0,
                "total_items_extracted": 0, "urls": [], "item_selector": None,
                "fields": {}, "fetcher": "run_saved_script", "proxies": [],
                "cookies": None, "created_at": datetime.now().isoformat(),
                "items": [], "failed": [],
            })

            def _work():
                try:
                    # This caller is an HTTP client, not an agent: the result must come
                    # back whole. A run that finished inside the 25s foreground window
                    # used to be capped like a tool result, so a fast incremental listen
                    # returned 25 of its 21,346 rows plus a TRUNCATED marker as a row.
                    _uncapped.on = True
                    _direct_run.on = True
                    try:
                        out = run_custom_playwright_script(
                            script_code=script["code"], cookies=cookies,
                            engine=script.get("engine") or "camoufox",
                            description=None,
                            params=params, save_as=script["name"],
                            timeout_seconds=SAVED_SCRIPT_TIMEOUT_SECONDS,
                            workflow_spec=None)
                    finally:
                        _uncapped.on = False
                        _direct_run.on = False

                    # Any real harvest exceeds the 25s foreground limit, so the call
                    # above returns a job_id for an INNER job and the work carries on
                    # elsewhere. Reporting this job complete at that point was wrong:
                    # a Wait-loop polling it saw done=true within seconds and fetched
                    # an output file that did not exist yet. Wait for the inner job.
                    inner = out.get("job_id") if isinstance(out, dict) else None
                    if inner:
                        log.info("Saved-script job %s is waiting on inner job %s.",
                                 job_id, inner)
                        with _jobs_lock:
                            j = _jobs_db.get(job_id)
                            if j is not None:
                                j["delegated_to"] = inner
                                _persist_job(j)
                        deadline = time.time() + SAVED_SCRIPT_TIMEOUT_SECONDS + 180
                        while time.time() < deadline:
                            with _jobs_lock:
                                ij = _jobs_db.get(inner)
                                state = ij.get("status") if ij else None
                                inner_items = list(ij.get("items") or []) if ij else []
                            if state and state != "processing":
                                out = (inner_items[0] if len(inner_items) == 1
                                       else {"items": inner_items})
                                break
                            time.sleep(3)
                        else:
                            out = {"error": "inner job did not finish within "
                                            f"{SAVED_SCRIPT_TIMEOUT_SECONDS + 180}s",
                                   "inner_job": inner}
                    failed_run = (
                        isinstance(out, dict)
                        and (
                            bool(out.get("error"))
                            or out.get("status") in {
                                "error",
                                "failed",
                                "failed_every_unit",
                                "timeout",
                                "rejected",
                                "publication_rejected",
                            }
                        )
                    )
                    items = _as_items(out)
                    status = "failed" if failed_run else "completed"
                except Exception as exc:
                    items, status = [{"error": repr(exc)[:400]}], "failed"
                with _jobs_lock:
                    job = _jobs_db.get(job_id)
                    if job is None:
                        return
                    job.update(status=status, items=items, processed_count=1,
                               total_items_extracted=len(items),
                               completed_at=datetime.now().isoformat())
                    _persist_job(job)

            _saved_script_pool.submit(_work)

            # Optional synchronous mode: ?wait=<seconds> (or "wait" in the body) holds the
            # request open until the job finishes, then returns the same payload as
            # GET /jobs/<id>. Workflow tools such as n8n can then call a script in one
            # HTTP node instead of building a Wait/poll loop around it. A job that
            # outlives the wait falls through to the normal 202, so nothing is lost.
            wait_raw = request.query_params.get("wait")
            if wait_raw is None and raw_body.strip():
                wait_raw = body.get("wait")
            try:
                wait_s = min(max(float(wait_raw or 0), 0.0), float(SAVED_SCRIPT_TIMEOUT_SECONDS))
            except (TypeError, ValueError):
                wait_s = 0.0
            if wait_s > 0:
                import asyncio
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    with _jobs_lock:
                        j = _jobs_db.get(job_id)
                        payload = dict(j) if j else None
                    if payload and payload.get("status") != "processing":
                        payload.pop("cookies", None)
                        payload["done"] = True
                        payload["job_id"] = job_id
                        return JSONResponse(_json_safe(payload))
                    await asyncio.sleep(2)

            return JSONResponse({
                "job_id": job_id, "script": script["name"], "status": "processing",
                "poll": f"/jobs/{job_id}",
                "execution_mode": script.get("execution_mode") or "legacy_script",
                "publication_status": script.get("publication_status") or "legacy_unverified",
                "timeout_seconds": SAVED_SCRIPT_TIMEOUT_SECONDS,
                # Echoed so the caller can see what actually took effect rather than
                # assuming. An empty object here means the script is running on its
                # own defaults.
                "params_applied": params,
                "message": "Running. Poll the job URL until done is true, then fetch "
                           "the output path it reports from /files/."
                           + ("" if params else
                              " NOTE: no params were supplied, so the script is running "
                              "entirely on its built-in defaults."),
            }, status_code=202)

        async def _datasets(_request):
            """Sealed datasets, newest first — id, label, mode, path, size."""
            out = []
            root = _sessions_root()
            with _sessions_lock:
                sessions = list(_sessions.values())
            for s in sessions:
                path = _dataset_path(s["session_id"])
                out.append({
                    "session_id": s["session_id"],
                    "label": s.get("label"),
                    "mode": s.get("mode") or "research",
                    "status": s.get("status"),
                    "pages": len(s.get("pages_index") or {}),
                    "sealed_at": s.get("sealed_at"),
                    "dataset_path": path,
                    "bytes": os.path.getsize(path) if os.path.exists(path) else 0,
                    "fetch": f"/files/{os.path.relpath(path, root).replace(os.sep, '/')}"
                             if os.path.exists(path) else None,
                })
            out.sort(key=lambda r: r.get("sealed_at") or "", reverse=True)
            return JSONResponse({"root": root, "count": len(out), "datasets": out})

        async def _file(request):
            """Serve any file a script wrote under the datasets root.

            Confined to that root: the requested path is resolved and rejected unless
            it is genuinely inside, so '../../etc/passwd' cannot escape.
            """
            rel = request.path_params["path"]
            root = os.path.realpath(_sessions_root())
            target = os.path.realpath(os.path.join(root, rel))
            if not (target == root or target.startswith(root + os.sep)):
                return JSONResponse({"error": "path outside the dataset root"},
                                    status_code=403)
            if not os.path.isfile(target):
                return JSONResponse({"error": "not found", "path": rel}, status_code=404)
            media = ("application/json" if target.endswith(".json")
                     else "application/x-ndjson" if target.endswith(".jsonl")
                     else "text/csv" if target.endswith(".csv")
                     else "text/plain")
            return FileResponse(target, media_type=media,
                                filename=os.path.basename(target))

        # ---- OAuth 2.1 -----------------------------------------------------
        # Only stood up when there is a static token to gate consent behind. With
        # no token the server is already unauthenticated, and an authorization
        # server whose consent step approves everyone would be theatre.
        oauth = (mcp_oauth.OAuthProvider(_sessions_root(), MCP_AUTH_TOKEN)
                 if MCP_AUTH_TOKEN else None)

        def _cors(payload, status=200):
            # Discovery is fetched cross-origin by browser-based clients.
            return JSONResponse(payload, status_code=status, headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            })

        async def _prm(request):
            return _cors(oauth.protected_resource_metadata(
                mcp_oauth.resolve_issuer(request)))

        async def _asm(request):
            return _cors(oauth.authorization_server_metadata(
                mcp_oauth.resolve_issuer(request)))

        async def _register(request):
            if request.method == "OPTIONS":
                return _cors({})
            try:
                body = await request.json()
            except Exception:
                return _cors({"error": "invalid_client_metadata",
                              "error_description": "body must be JSON"}, 400)
            status, payload = oauth.register_client(body or {})
            return _cors(payload, status)

        # The authorization request's parameters have to survive the consent POST,
        # so they are re-posted as hidden fields rather than parked in server state.
        _AUTH_PARAMS = ("client_id", "redirect_uri", "response_type", "state",
                        "code_challenge", "code_challenge_method", "scope", "resource")

        async def _authorize(request):
            if request.method == "GET":
                params = {k: request.query_params.get(k, "") for k in _AUTH_PARAMS}
                err = oauth.validate_authorization_request(params)
                if err:
                    return HTMLResponse(
                        mcp_oauth.consent_page("", {}, err), status_code=400)
                client = oauth.get_client(params["client_id"])
                return HTMLResponse(mcp_oauth.consent_page(
                    client.get("client_name", ""), params))

            form = await request.form()
            params = {k: str(form.get(k, "") or "") for k in _AUTH_PARAMS}
            err = oauth.validate_authorization_request(params)
            if err:
                return HTMLResponse(mcp_oauth.consent_page("", {}, err), status_code=400)

            client = oauth.get_client(params["client_id"])
            if not oauth.consent_credential_ok(str(form.get("consent_token", ""))):
                log.warning("Rejected OAuth consent for client_id=%s: wrong token.",
                            params["client_id"])
                return HTMLResponse(
                    mcp_oauth.consent_page(client.get("client_name", ""), params,
                                           "That is not the server auth token."),
                    status_code=401)

            code = oauth.issue_code(params)
            log.info("Issued OAuth authorization code to %r",
                     client.get("client_name", params["client_id"]))
            return RedirectResponse(
                mcp_oauth.redirect_with_code(params["redirect_uri"], code,
                                             params.get("state", "")),
                status_code=302)

        async def _token(request):
            if request.method == "OPTIONS":
                return _cors({})
            form = {k: str(v) for k, v in (await request.form()).items()}
            grant = form.get("grant_type", "")
            if grant == "authorization_code":
                status, payload = oauth.exchange_code(form)
            elif grant == "refresh_token":
                status, payload = oauth.refresh(form)
            else:
                status, payload = 400, {
                    "error": "unsupported_grant_type",
                    "error_description": f"grant_type {grant!r} is not supported"}
            return _cors(payload, status)

        async def _revoke(request):
            if request.method == "OPTIONS":
                return _cors({})
            form = await request.form()
            oauth.revoke(str(form.get("token", "")))
            return _cors({})  # RFC 7009: always 200, even for unknown tokens

        oauth_routes = []
        if oauth:
            oauth_routes = [
                # Clients probe both the bare document and a path-suffixed variant
                # scoped to the resource. Serve both rather than betting on which.
                Route("/.well-known/oauth-protected-resource", _prm),
                Route("/.well-known/oauth-protected-resource/{rest:path}", _prm),
                Route("/.well-known/oauth-authorization-server", _asm),
                Route("/.well-known/oauth-authorization-server/{rest:path}", _asm),
                Route("/register", _register, methods=["POST", "OPTIONS"]),
                Route("/authorize", _authorize, methods=["GET", "POST"]),
                Route("/token", _token, methods=["POST", "OPTIONS"]),
                Route("/revoke", _revoke, methods=["POST", "OPTIONS"]),
            ]

        # Combine the ROUTES of both, and inherit the streamable app's lifespan —
        # that lifespan is what starts the session manager streamable-HTTP needs.
        # Mounting the two apps instead would nest their paths (/mcp/mcp).
        app = Starlette(
            routes=[
                *http_app.routes, *sse_app.routes,
                Route("/health", _health),
                Route("/jobs/{job_id}", _job),
                Route("/datasets", _datasets),
                Route("/readme", _readme),
                Route("/scripts", _scripts),
                Route("/scripts/{name}/run", _run_script, methods=["POST"]),
                Route("/files/{path:path}", _file),
                *oauth_routes,
            ],
            lifespan=http_app.router.lifespan_context,
        )

        paths = sorted({
            getattr(r, "path", None) or getattr(r, "path_format", "?")
            for r in app.routes
        })

        if MCP_AUTH_TOKEN:
            app = _BearerAuthMiddleware(app, MCP_AUTH_TOKEN, oauth)
            log.info("Bearer token auth ENABLED. /health stays open; everything else "
                     "requires Authorization: Bearer <MCP_AUTH_TOKEN>.")
            log.info("OAuth 2.1 ENABLED. Discovery at /.well-known/"
                     "oauth-protected-resource, consent gated behind MCP_AUTH_TOKEN. "
                     "claude.ai custom connectors can now authorize themselves.")
        else:
            log.warning(
                "MCP_AUTH_TOKEN is not set — this server is UNAUTHENTICATED. Safe only "
                "while port 8000 is reachable from a private network. Set MCP_AUTH_TOKEN "
                "before exposing it through any tunnel."
            )
        if ALLOW_CODE_EXECUTION:
            log.warning(
                "Arbitrary code execution is ENABLED (execute_browser_script, "
                "run_custom_playwright_script). Combined with no auth this is remote "
                "code execution as root for anyone who can reach port 8000. Set "
                "MCP_ALLOW_CODE_EXECUTION=0 before exposing this server."
                if not MCP_AUTH_TOKEN else
                "Arbitrary code execution is ENABLED and gated behind the auth token. "
                "Set MCP_ALLOW_CODE_EXECUTION=0 if callers do not need it."
            )
        else:
            log.info("Arbitrary code execution is DISABLED.")

        log.info("Dual transport ready. Routes: %s", paths)
        log.info("  streamable-HTTP (use this for n8n) -> http://<host>:%d/mcp", SERVER_PORT)
        log.info("  SSE (deprecated, legacy clients)   -> http://<host>:%d/sse", SERVER_PORT)
        log.info("  health (no auth)                   -> http://<host>:%d/health", SERVER_PORT)
        log.info("  job status  (no LLM, for Wait nodes) -> http://<host>:%d/jobs/<job_id>", SERVER_PORT)
        log.info("  dataset list                         -> http://<host>:%d/datasets", SERVER_PORT)
        log.info("  file fetch                           -> http://<host>:%d/files/<relpath>", SERVER_PORT)
        log.info("  script library                       -> http://<host>:%d/scripts", SERVER_PORT)
        log.info("  run a saved script (NO LLM)          -> POST http://<host>:%d/scripts/<name>/run", SERVER_PORT)

        uvicorn.run(app, host=SERVER_HOST, port=SERVER_PORT, log_level="info")
        return
    except Exception as exc:
        log.error(
            "Could not build the dual-transport app (%s: %s). Falling back to SSE ONLY "
            "— /mcp will 404 and n8n's streamable-HTTP client will not connect. "
            "Check that the installed mcp is new enough to expose "
            "streamable_http_app(); 1.3.0 is not.",
            type(exc).__name__, exc,
        )

    mcp.run(transport="sse")


if __name__ == "__main__":
    log.info(
        "Starting Scrapling MCP Server on %s:%d "
        "(foreground ceiling %ds, background ceiling %ds, max %d concurrent tools)",
        SERVER_HOST, SERVER_PORT, MCP_TOOL_TIMEOUT_SECONDS,
        MCP_BACKGROUND_TIMEOUT_SECONDS, MCP_MAX_CONCURRENT_TOOLS,
    )
    log.info("Research datasets -> %s (idle seal after %ds)",
             _sessions_root(), SESSION_IDLE_SECONDS)
    _serve()
