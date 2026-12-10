"""Regression suite pinning the server.py hardening fixes.

Runs on Laptop B with NO runtime dependencies installed: scrapling, lxml,
markdownify and mcp are stubbed, because every behaviour under test is pure
Python or thread/IO logic. Run it before every push.

    python tests/test_server_logic.py

Exits non-zero on any failure.
"""
import importlib
import json
import os
import sys
import tempfile
import time
import types

try:
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    # Piped over stdin (docker exec -i scraper-mcp python - < this_file), so
    # __file__ does not exist. Inside the container the repo lives at /app.
    REPO = "/app"
SCRATCH = tempfile.mkdtemp(prefix="mcpjobs_")

os.environ["MCP_JOBS_DIR"] = SCRATCH
os.environ["MCP_TOOL_TIMEOUT_SECONDS"] = "1"      # keep the suite fast
os.environ["MCP_BACKGROUND_TIMEOUT_SECONDS"] = "20"
os.environ["MCP_MAX_CONCURRENT_TOOLS"] = "4"

sys.path.insert(0, REPO)


# ---------------------------------------------------------------- stub modules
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


def _install_stubs():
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
    # submodule. Stub the whole path so the real patch branch is exercised rather
    # than its except-fallback.
    _stub("scrapling.engines")
    _stub("scrapling.engines.toolbelt")
    _stub("scrapling.engines.toolbelt.fingerprints",
          chromium_version=149, chrome_version=149)
    sys.modules["scrapling"].engines = sys.modules["scrapling.engines"]
    sys.modules["scrapling.engines"].toolbelt = sys.modules["scrapling.engines.toolbelt"]
    sys.modules["scrapling.engines.toolbelt"].fingerprints = \
        sys.modules["scrapling.engines.toolbelt.fingerprints"]


_install_stubs()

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


# --------------------------------------------------------------------- Fix 4
print("\n[Fix 4] _cookie_domain — the lstrip('w.') prefix bug")
check("www stripped", server._cookie_domain("https://www.example.com/x"), ".example.com")
check("weather.com intact", server._cookie_domain("https://weather.com"), ".weather.com")
check("web.site.com intact", server._cookie_domain("https://web.site.com"), ".web.site.com")
check("wwe.com intact", server._cookie_domain("https://wwe.com"), ".wwe.com")
check("localhost undotted", server._cookie_domain("http://localhost:8000"), "localhost")
check("ip literal undotted", server._cookie_domain("http://127.0.0.1:9000"), "127.0.0.1")
check("no host -> empty", server._cookie_domain("not a url"), "")
_c = server._format_playwright_cookies({"sid": '"abc"'}, "https://www.weather.com")
check("playwright cookie domain", _c[0]["domain"], ".weather.com")
check("quotes stripped from value", _c[0]["value"], "abc")

# --------------------------------------------------------------------- _is_blocked
print("\n[Hardening] _is_blocked — strong signals beat the 500-word bailout")
_filler = "content " * 900
check_true("long cloudflare page IS blocked",
           server._is_blocked(_filler + " Please verify you are a human "))
check_true("long clean page NOT blocked", not server._is_blocked(_filler))
check_true("long article mentioning 'captcha' NOT blocked",
           not server._is_blocked(_filler + " we discuss captcha design "),
           "generic terms must only fire on short pages")
check_true("short captcha page IS blocked", server._is_blocked("<html>captcha</html>"))
check_true("empty IS blocked", server._is_blocked(""))
check_true("whitespace IS blocked", server._is_blocked("   \n "))
check_true("google consent wall IS blocked",
           server._is_blocked(_filler + " before you continue to google "))

# --------------------------------------------------------------------- Fix 5 / 6
print("\n[Fix 5] dead _is_usable_serp removed (it gated on raw HTML)")
check_true("_is_usable_serp gone", not hasattr(server, "_is_usable_serp"))

print("\n[Fix 6] dead REST imports removed")
for _sym in ("JSONResponse", "Response", "Request", "functools"):
    check_true(f"{_sym} not bound", not hasattr(server, _sym))

# --------------------------------------------------------------------- invariant
print("\n[Invariant] foreground ceiling hard-capped at 25s")
os.environ["MCP_TOOL_TIMEOUT_SECONDS"] = "999"
_probe = importlib.reload(server)
check("env 999 clamped to 25", _probe.MCP_TOOL_TIMEOUT_SECONDS, 25)
os.environ["MCP_TOOL_TIMEOUT_SECONDS"] = "1"
server = importlib.reload(server)
check("env 1 honoured", server.MCP_TOOL_TIMEOUT_SECONDS, 1)

# --------------------------------------------------------------------- Fix 8
print("\n[Fix 8] _json_safe keeps Image objects out of the job store")
_payload = server._json_safe(
    {"img": _Image(b"\x89PNG", "png"), "raw": b"1234", "n": [1, {"x": None}]}
)
check_true("Image -> descriptor", _payload["img"]["type"] == "image", _payload)
check("bytes -> summary", _payload["raw"], "<4 bytes of binary data>")
check("nested preserved", _payload["n"], [1, {"x": None}])
json.dumps(_payload)
print("  PASS  json.dumps(_json_safe(...)) does not raise")

# --------------------------------------------------------------------- Fix 1
print("\n[Fix 1] _run_with_timeout separates raise / timeout / success")


def _ok():
    return {"value": 42}


def _boom():
    raise ValueError("Invalid URL: garbage")


def _slow():
    time.sleep(4)
    return {"value": "late"}


def _slow_image():
    time.sleep(4)
    return ["shot taken", _Image(b"\x89PNG", "png")]


check("success passes through", server._run_with_timeout("t_ok", _ok), {"value": 42})

print("  (the ValueError traceback below is deliberate — _boom is the test input)")
_err = server._run_with_timeout("t_boom", _boom)
check_true("raise -> NO job_id", "job_id" not in _err, _err)
check("raise -> status failed", _err.get("status"), "failed")
check("raise -> error_type surfaced", _err.get("error_type"), "ValueError")
check_true("raise -> message preserved", "Invalid URL" in _err.get("error", ""), _err)

_slow_job = server._run_with_timeout("t_slow", _slow)
check_true("timeout -> job_id issued", "job_id" in _slow_job, _slow_job)
check("timeout -> processing", _slow_job.get("status"), "processing")

_img_job = server._run_with_timeout("t_slow_image", _slow_image)
check_true("image timeout -> job_id", "job_id" in _img_job, _img_job)

print("\n[Fix 9] HTTP saved-script runs are not capped like agent tool results")


def _many_rows():
    return {"new_rows": [{"i": i} for i in range(300)], "note": "x" * 50000}


_agent = server._run_with_timeout("t_rows_agent", _many_rows)
check("agent call: list capped", len(_agent["new_rows"]), server.MCP_MAX_RESULT_ITEMS + 1)
check_true("agent call: marker appended", "TRUNCATED" in str(_agent["new_rows"][-1]), _agent["new_rows"][-1])
server._uncapped.on = True
try:
    _http = server._run_with_timeout("t_rows_http", _many_rows)
finally:
    server._uncapped.on = False
check("http call: every row returned", len(_http["new_rows"]), 300)
check("http call: long string intact", len(_http["note"]), 50000)
check_true("flag resets after the call", not server._caps_disabled(), server._caps_disabled())

# --------------------------------------------------------------------- Fix 7
print("\n[Fix 7] job persistence survives the auto_sync docker restart")
time.sleep(6)  # let both offloaded jobs land

_done = server.check_scrape_job(_slow_job["job_id"])
check("offloaded job completed", _done["status"], "completed")
check("offloaded result captured", _done["items"], [{"value": "late"}])
json.dumps(_done)

_img_done = server.check_scrape_job(_img_job["job_id"])
check("image job completed", _img_done["status"], "completed")
json.dumps(_img_done)  # pre-fix this raised TypeError on the Image object
print("  PASS  check_scrape_job on an image job is JSON-serialisable")

check_true("job file written to disk",
           os.path.exists(os.path.join(SCRATCH, _slow_job["job_id"] + ".json")),
           os.listdir(SCRATCH))
check("unknown job -> not_found",
      server.check_scrape_job("job_doesnotexist")["status"], "not_found")

# A job left mid-flight by a restart must not look like it is still progressing.
# created_at MUST be generated at runtime — a hardcoded date silently starts
# failing once it drifts past JOB_TTL_SECONDS, which is exactly what happened.
from datetime import datetime as _dt, timedelta as _td  # noqa: E402

_stuck = {"id": "job_stuck123", "status": "processing",
          "created_at": _dt.now().isoformat(),
          "total_urls": 5, "processed_count": 2, "total_items_extracted": 2,
          "items": [{"a": 1}], "failed": []}
with open(os.path.join(SCRATCH, "job_stuck123.json"), "w", encoding="utf-8") as f:
    json.dump(_stuck, f)

# And one that IS past its TTL, which must be pruned rather than restored.
_expired = dict(_stuck, id="job_expired1",
                created_at=(_dt.now() - _td(seconds=server.JOB_TTL_SECONDS + 60)).isoformat())
with open(os.path.join(SCRATCH, "job_expired1.json"), "w", encoding="utf-8") as f:
    json.dump(_expired, f)

server = importlib.reload(server)
_recovered = server.check_scrape_job("job_stuck123")
check("survives restart", _recovered["status"], "interrupted")
check("partial items kept", _recovered["items"], [{"a": 1}])
check_true("interrupted explains itself",
           "restart" in (_recovered.get("error") or "").lower(), _recovered)
check("expired job pruned, not restored",
      server.check_scrape_job("job_expired1")["status"], "not_found")
check_true("expired job file deleted from disk",
           not os.path.exists(os.path.join(SCRATCH, "job_expired1.json")))

# --------------------------------------------------------------------- Fix 3
print("\n[Fix 3] admission control instead of phantom timeouts")


def _hog():
    time.sleep(8)
    return "done"


_hogs = [server._run_with_timeout(f"hog{i}", _hog)
         for i in range(server.MCP_MAX_CONCURRENT_TOOLS)]
check_true("all slots taken by offloaded work", all("job_id" in h for h in _hogs), _hogs)
_rejected = server._run_with_timeout("overflow", _ok)
check("saturated -> explicit rejection", _rejected.get("error"), "server_saturated")
check("saturated -> status rejected", _rejected.get("status"), "rejected")
check_true("saturated -> no phantom job_id", "job_id" not in _rejected, _rejected)

# --------------------------------------------------------------------- guards
print("\n[Hardening] empty HTML never reaches lxml (which raises ParserError)")
check("markdown empty guard", server._html_to_markdown("")["word_count"], 0)
check("markdown whitespace guard", server._html_to_markdown("   ")["markdown"], "")
check("clean_html empty guard", server._clean_html("")["content"], "")
check("clean_html links guard", server._clean_html("", include_links=True)["links"], [])

print("\n[Hardening] input validation")
check("scheme added", server._validate_url("example.com/a"), "https://example.com/a")
for _bad in ("", "   ", None):
    try:
        server._validate_url(_bad)
        check_true(f"reject {_bad!r}", False, "no exception raised")
    except (ValueError, AttributeError, TypeError):
        check_true(f"reject {_bad!r}", True)
check("cookie string parsed", server._parse_cookies("a=1; b=2"), {"a": "1", "b": "2"})
check("blank cookies -> None", server._parse_cookies("   "), None)
check_true("stealth fetch caps under the tool ceiling",
           server.STEALTH_FETCH_TIMEOUT_SECONDS < 25)

# --------------------------------------------------------------------- SERP breaker
print("\n[SERP breaker] the cascade now remembers which engines are dead")

_real_md = server._html_to_markdown
_real_fast, _real_stealth = server._fetch_fast, server._fetch_stealth
CALLS = []


class _Res:
    status = 200
    body = b"<html><body>plenty of words here</body></html>"


def _install_serp_fakes(good_engines):
    """Only URLs whose host matches good_engines return usable content."""
    CALLS.clear()

    def _fake_fetch(u, **k):
        CALLS.append(u)
        if not any(g in u for g in good_engines):
            raise RuntimeError("blocked")
        return _Res()

    server._fetch_fast = _fake_fetch
    server._fetch_stealth = _fake_fetch
    server._html_to_markdown = lambda raw, css_selector=None: {
        "title": "t", "markdown": "w " * 60, "content": "w " * 60,
        "word_count": 60, "has_tables": False, "table_count": 0,
    }
    server._serp_reset_breakers()


GOOG = "https://www.google.com/search?q=test+query"

# Google always fails; DuckDuckGo always works.
_install_serp_fakes(["duckduckgo"])
r1 = server._serp_failover(GOOG)
check("falls through to duckduckgo", r1.get("failover_engine"), "duckduckgo")
check("first call tries google first", 3, len(r1["serp_attempts"]))
first_call_count = len(CALLS)
check_true("first call really hit google", any("google" in c for c in CALLS), CALLS)

# Repeat until the breaker trips, then confirm google is skipped entirely.
for _ in range(3):
    server._serp_failover(GOOG)
CALLS.clear()
r2 = server._serp_failover(GOOG)
check("still answers after tripping", r2.get("failover_engine"), "duckduckgo")
check_true("google is no longer contacted at all",
           not any("google.com/search" in c for c in CALLS), CALLS)
check("one request instead of three", len(CALLS), 1)
check_true("attempts shrank to the working tier",
           len(r2["serp_attempts"]) == 1, r2["serp_attempts"])

print("\n[SERP breaker] the breaker itself trips when a tier is genuinely probed")
# The last-good preference above means Google stops being tried at all, so its
# failure count never grows. Clear that preference each call to force real probes
# and exercise the breaker path proper.
_install_serp_fakes(["duckduckgo"])
for _ in range(server.SERP_BREAKER_THRESHOLD):
    server._serp_last_good = None
    server._serp_failover(GOOG)
check_true("google_fast breaker is open", server._serp_breaker_open("google_fast"),
           server._serp_health)
server._serp_last_good = None
CALLS.clear()
r3 = server._serp_failover(GOOG)
check_true("skipped tiers are reported",
           "google_fast" in (r3.get("serp_skipped") or []), r3.get("serp_skipped"))
check_true("tripped google is not contacted even without a last-good hint",
           not any("google.com/search" in c for c in CALLS), CALLS)
check("still answers", r3.get("failover_engine"), "duckduckgo")

print("\n[SERP breaker] cooldown re-probes, so adding proxies self-heals")
server._serp_health["google_fast"]["opened_at"] = (
    server.time.monotonic() - server.SERP_BREAKER_COOLDOWN - 1
)
check_true("cooled-down breaker closes", not server._serp_breaker_open("google_fast"))

print("\n[SERP breaker] never gives up permanently")
_install_serp_fakes(["nothing-works"])
for _ in range(6):
    dead = server._serp_failover(GOOG)
check_true("exhausted cascade reports an error", "error" in dead, dead)
_install_serp_fakes(["bing"])
for _ in range(5):
    revived = server._serp_failover(GOOG)
    if revived.get("failover_engine"):
        break
check("recovers once an engine works again", revived.get("failover_engine"), "bing")

server._html_to_markdown = _real_md
server._fetch_fast, server._fetch_stealth = _real_fast, _real_stealth

# ------------------------------------------------- engine availability probes
print("\n[Engine probe] a check that lies is worse than no check")
# Regression: this used to be importlib.find_spec("camoufox"), which is true whenever
# scrapling[all] is installed — so it reported "camoufox: yes" on a machine with no
# Camoufox BROWSER at all, which is exactly the state Laptop A was in.

_saved = {k: sys.modules.get(k) for k in ("camoufox", "camoufox.pkgman", "playwright")}


def _restore_engine_modules():
    for k, v in _saved.items():
        if v is None:
            sys.modules.pop(k, None)
        else:
            sys.modules[k] = v


# 1. package importable but pkgman missing -> must be "unknown", never "yes"
_stub("camoufox")
sys.modules.pop("camoufox.pkgman", None)
_state, _detail = server._probe_camoufox()
check("package-only, no pkgman -> unknown", _state, "unknown")
check_true("does not claim yes", _state != "yes", _detail)

# 2. pkgman present but the browser was never downloaded -> "no"
_stub("camoufox.pkgman",
      installed_verstr=lambda: (_ for _ in ()).throw(FileNotFoundError("no browser")))
sys.modules["camoufox"].pkgman = sys.modules["camoufox.pkgman"]
_state, _detail = server._probe_camoufox()
check("pkgman raises FileNotFoundError -> no", _state, "no")
check_true("explains it was never downloaded", "never downloaded" in _detail, _detail)

# 3. browser genuinely present -> "yes"
_stub("camoufox.pkgman", installed_verstr=lambda: "135.0-beta.24")
sys.modules["camoufox"].pkgman = sys.modules["camoufox.pkgman"]
_state, _detail = server._probe_camoufox()
check("real browser version -> yes", _state, "yes")
check_true("reports the version", "135.0" in _detail, _detail)

# 4. an unexpected exception must degrade to unknown, not to yes
_stub("camoufox.pkgman",
      installed_verstr=lambda: (_ for _ in ()).throw(RuntimeError("weird")))
sys.modules["camoufox"].pkgman = sys.modules["camoufox.pkgman"]
check("unexpected error -> unknown", server._probe_camoufox()[0], "unknown")

# 5. package absent entirely -> "no"
sys.modules.pop("camoufox", None)
sys.modules.pop("camoufox.pkgman", None)
_state, _detail = server._probe_camoufox()
check("no package at all -> no", _state, "no")

# playwright: same package-vs-binary distinction
sys.modules.pop("playwright", None)
check("no playwright package -> no", server._probe_playwright_chromium()[0], "no")
_stub("playwright")
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tempfile.mkdtemp(prefix="pwempty_")
check("package but empty browser dir -> no", server._probe_playwright_chromium()[0], "no")
_pw = tempfile.mkdtemp(prefix="pwfull_")
os.makedirs(os.path.join(_pw, "chromium-1148"))
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _pw
_state, _detail = server._probe_playwright_chromium()
check("chromium dir present -> yes", _state, "yes")
check_true("names the build", "chromium-1148" in _detail, _detail)
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = tempfile.mkdtemp(prefix="pwgone_") + "/missing"
check("missing cache dir -> unknown", server._probe_playwright_chromium()[0], "unknown")
del os.environ["PLAYWRIGHT_BROWSERS_PATH"]

server._log_engine_availability()   # must never raise
print("  PASS  _log_engine_availability() survives every probe state")
_restore_engine_modules()

print("\n" + "=" * 62)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("ALL CHECKS PASSED")
