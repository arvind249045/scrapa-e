"""Regression suite for the visual browser automation tools.

A fake page stands in for Playwright, so this runs on Laptop B with no browser.
It CANNOT validate the annotation JavaScript or real Playwright behaviour — that
is what tests/live_smoke_browser.py on Laptop A is for. What it does cover is the
action dispatch table, ref validation, stale-ref handling, observation rendering
and every no-session path: the parts most likely to break from a typo.

    python tests/test_browser_tools.py
"""
import json
import os
import sys
import tempfile
import types

try:
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    # Piped over stdin inside the container, where the repo lives at /app.
    REPO = "/app"
os.environ["MCP_JOBS_DIR"] = tempfile.mkdtemp(prefix="mcpjobs_")
os.environ["MCP_SESSIONS_DIR"] = tempfile.mkdtemp(prefix="mcpdatasets_")
os.environ["MCP_TOOL_TIMEOUT_SECONDS"] = "10"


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
_stub("lxml.html", fromstring=lambda s: (_ for _ in ()).throw(RuntimeError("stub")),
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


# ------------------------------------------------------------------ fake page
ELEMENTS = [
    {"ref": 1, "tag": "input", "type": "email", "label": "Email address",
     "href": None, "disabled": False, "checked": None, "box": [10, 20, 200, 30]},
    {"ref": 2, "tag": "button", "type": None, "label": "Sign in",
     "href": None, "disabled": False, "checked": None, "box": [10, 60, 90, 34]},
    {"ref": 3, "tag": "input", "type": "checkbox", "label": "Remember me",
     "href": None, "disabled": False, "checked": False, "box": [10, 100, 16, 16]},
    {"ref": 4, "tag": "button", "type": None, "label": "Disabled thing",
     "href": None, "disabled": True, "checked": None, "box": [10, 130, 90, 30]},
]

MISSING_REFS = {99}


class FakeLocator:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel
        self.ref = None
        if "data-mcp-ref" in sel:
            self.ref = int(sel.split('"')[1])

    def count(self):
        return 0 if self.ref in MISSING_REFS else 1

    @property
    def first(self):
        return self

    def _log(self, what, *a):
        self.page.calls.append((what, self.ref) + a)

    def scroll_into_view_if_needed(self, **k):
        self._log("scroll_into_view")

    def click(self, **k):
        self._log("click")
        self.page.url = "https://after-click.test/"

    def fill(self, v, **k):
        self._log("fill", v)

    def type(self, v, **k):
        self._log("type", v)

    def press(self, k_, **k):
        self._log("press", k_)

    def hover(self, **k):
        self._log("hover")

    def check(self, **k):
        self._log("check")

    def select_option(self, **k):
        if "value" in k:
            raise RuntimeError("no such value")   # force the label fallback
        self._log("select", k.get("label"))


class FakeKeyboard:
    def __init__(self, page):
        self.page = page

    def press(self, key):
        self.page.calls.append(("keyboard", key))


class FakePage:
    def __init__(self):
        self.url = "https://start.test/"
        self.calls = []
        self.keyboard = FakeKeyboard(self)
        self.shots = 0

    def is_closed(self):
        return False

    def title(self):
        return "Fake Page"

    def set_default_timeout(self, *a):
        pass

    def evaluate(self, js, *a):
        if "querySelectorAll" in js and "data-mcp-ref" in js:
            return {"elements": [dict(e) for e in ELEMENTS], "url": self.url,
                    "title": "Fake Page", "scroll_y": 0, "page_height": 2400,
                    "viewport": [1280, 800]}
        if "innerText" in js:
            return "Line one\n\n\n\nLine two   \n"
        if "scrollTo" in js or "scrollBy" in js:
            self.calls.append(("scroll_js", js.strip()[:40]))
            return None
        return None

    def screenshot(self, **k):
        self.shots += 1
        assert k.get("type") == "jpeg", "screenshots must be JPEG to control token cost"
        return b"\xff\xd8\xff\xe0fakejpeg"

    def locator(self, sel):
        return FakeLocator(self, sel)

    def wait_for_load_state(self, *a, **k):
        pass

    def wait_for_timeout(self, *a, **k):
        pass

    def goto(self, u, **k):
        self.url = u
        self.calls.append(("goto", u))

    def go_back(self, **k):
        self.calls.append(("go_back",))

    def go_forward(self, **k):
        self.calls.append(("go_forward",))

    def reload(self, **k):
        self.calls.append(("reload",))


# ------------------------------------------------------------- no-session paths
print("\n[Browser] no session open — every tool answers instead of exploding")
check("observe", server.browser_observe()["status"], "no_session")
check("act", server.browser_act(action="click", ref=1)["status"], "no_session")
check("read_text", server.browser_read_text()["status"], "no_session")
check("close is idempotent", server.browser_close()["status"], "ok")
check("console reports closed", server.browser_console()["session_open"], False)

# ------------------------------------------------------------------- install
PAGE = FakePage()
server._browser_pages.clear()
server._browser_pages.append(PAGE)
server._browser_engine = "fake"

# ------------------------------------------------------------------ observe
print("\n[Browser] observation shape")
obs = server.browser_observe()
check_true("returns [text, image]", isinstance(obs, list) and len(obs) == 2, obs)
text, img = obs
check_true("image is jpeg", getattr(img, "format", None) == "jpeg", img)
check_true("text lists every ref", all(f"[{i}]" in text for i in (1, 2, 3, 4)), text)
check_true("labels carried through", '"Sign in"' in text, text)
check_true("disabled flagged", "disabled" in text, text)
check_true("checkbox state flagged", "unchecked" in text, text)
check_true("scroll position shown", "SCROLL" in text and "2400" in text, text)
check_true("url shown", "https://start.test/" in text, text)

print("\n[Browser] text-only mode skips the image (much cheaper)")
cheap = server.browser_observe(visual=False)
check("no image returned", len(cheap), 1)
check_true("still indexes elements", "[2]" in cheap[0], cheap[0])

# ------------------------------------------------------------------- actions
print("\n[Browser] action dispatch")
PAGE.calls.clear()
server.browser_act(action="click", ref=2)
check_true("click scrolls into view first",
           ("scroll_into_view", 2) in PAGE.calls, PAGE.calls)
check_true("click dispatched", ("click", 2) in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="type", ref=1, text="me@example.com")
check_true("type clears the field first", ("fill", 1, "") in PAGE.calls, PAGE.calls)
check_true("type sends the text", ("type", 1, "me@example.com") in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="append", ref=1, text="more")
check_true("append does NOT clear",
           not any(c[0] == "fill" for c in PAGE.calls), PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="type", ref=1, text="q", submit=True)
check_true("submit presses Enter", ("press", 1, "Enter") in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="hover", ref=2)
check_true("hover dispatched", ("hover", 2) in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="check", ref=3)
check_true("check dispatched", ("check", 3) in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="select", ref=1, text="Option B")
check_true("select falls back to label when value fails",
           ("select", 1, "Option B") in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
for d, marker in (("down", "scrollBy"), ("up", "scrollBy"), ("top", "scrollTo"), ("bottom", "scrollTo")):
    PAGE.calls.clear()
    server.browser_act(action="scroll", direction=d)
    check_true(f"scroll {d}", any(marker in c[1] for c in PAGE.calls if c[0] == "scroll_js"), PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="press", key="Escape")
check_true("press dispatched", ("keyboard", "Escape") in PAGE.calls, PAGE.calls)

PAGE.calls.clear()
server.browser_act(action="navigate", url="example.org/page")
check_true("navigate normalises the URL",
           ("goto", "https://example.org/page") in PAGE.calls, PAGE.calls)

for act, marker in (("back", "go_back"), ("forward", "go_forward"), ("reload", "reload")):
    PAGE.calls.clear()
    server.browser_act(action=act)
    check_true(f"{act} dispatched", any(c[0] == marker for c in PAGE.calls), PAGE.calls)

PAGE.calls.clear()
res = server.browser_act(action="wait", amount=50)
check_true("wait returns an observation", isinstance(res, list), res)

# ------------------------------------------------------------- error handling
print("\n[Browser] bad input is explained, not crashed")
check("unknown action rejected",
      server.browser_act(action="frobnicate")["status"], "error")
check_true("unknown action lists valid ones",
           "click" in server.browser_act(action="frobnicate")["valid_actions"])
for act in ("click", "type", "hover", "check", "select"):
    r = server.browser_act(action=act, text="x")
    check_true(f"{act} without ref is rejected", r.get("status") == "error", r)
    check_true(f"{act} error names the fix", "browser_observe" in r.get("error", ""), r)
check_true("type without text is rejected",
           server.browser_act(action="type", ref=1).get("status") == "error")
check_true("select without text is rejected",
           server.browser_act(action="select", ref=1).get("status") == "error")
check_true("navigate without url is rejected",
           server.browser_act(action="navigate").get("status") == "error")
check_true("press without key is rejected",
           server.browser_act(action="press").get("status") == "error")

print("\n[Browser] stale refs fail loudly instead of clicking the wrong thing")
stale = server.browser_act(action="click", ref=99)
check("stale ref -> failed status", stale.get("status"), "failed")
check_true("stale ref explains itself",
           "no longer exists" in stale.get("error", ""), stale)
check_true("stale ref tells you to re-observe",
           "browser_observe" in stale.get("error", ""), stale)

# ------------------------------------------------------------------ read text
print("\n[Browser] cheap text read")
rt = server.browser_read_text()
check("blank runs collapsed", rt["text"], "Line one\n\nLine two")
check("word count reported", rt["word_count"], 4)
check_true("no image in a text read", "markdown" not in rt and isinstance(rt["text"], str))
capped = server.browser_read_text(max_chars=5)
check("respects max_chars", len(capped["text"]), 5)
check("flags truncation", capped["truncated"], True)

# ------------------------------------------------------------------- console
print("\n[Browser] console capture")
server._browser_console.clear()
server._on_console(types.SimpleNamespace(type="error", text="Uncaught TypeError: x"))
server._on_console(types.SimpleNamespace(type="warning", text="deprecated"))
server._on_console(types.SimpleNamespace(type="log", text="chatter"))
c = server.browser_console()
check("errors and warnings kept, logs dropped", c["count"], 2)
check_true("error text preserved", "TypeError" in json.dumps(c["entries"]), c)
obs_with_err = server.browser_observe()[0]
check_true("errors surface in the observation", "CONSOLE ERRORS" in obs_with_err, obs_with_err)

print("\n[Browser] dialogs are recorded and dismissed, never accepted")
dismissed = {}


class FakeDialog:
    type = "confirm"
    message = "Delete everything?"

    def dismiss(self):
        dismissed["yes"] = True

    def accept(self):
        dismissed["accepted"] = True


server._browser_events.clear()
server._on_dialog(FakeDialog())
check_true("dialog dismissed", dismissed.get("yes") is True, dismissed)
check_true("dialog NOT auto-accepted", "accepted" not in dismissed, dismissed)
ev = json.dumps(list(server._browser_events))
check_true("dialog recorded for the agent", "Delete everything?" in ev, ev)

print("\n[Browser] popups are followed automatically")
POPUP = FakePage()
POPUP.url = "https://popup.test/"
server._on_popup(POPUP)
check_true("active page follows the popup", server._active_page() is POPUP)


class ClosedPage(FakePage):
    def is_closed(self):
        return True


server._browser_pages.append(ClosedPage())
check_true("closed pages are skipped", server._active_page() is POPUP)

print("\n[Browser] teardown clears state")
# Leave the pages in place — close must actually have a session to tear down,
# otherwise it short-circuits as a no-op and clears nothing.
check_true("a session is open before close", server._active_page() is not None)
server.browser_close()
check_true("no pages after close", server._active_page() is None)
check("console cleared", len(server._browser_console), 0)

print("\n[Browser] a half-started Camoufox must not poison the Chromium fallback")
# Regression: Camoufox subclasses Playwright's sync context manager, so .start()
# brings up the driver AND its event loop BEFORE launching the browser. A launch
# failure (e.g. missing libgtk-3.so.0) therefore left a live loop on the thread, and
# the Chromium fallback then died with "Playwright Sync API inside the asyncio loop"
# — reporting an asyncio error for what was really a missing system library.
import asyncio      # noqa: E402
import threading    # noqa: E402

_disposed = []


class _HalfStarted:
    def stop(self):
        _disposed.append("stop")


class _OnlyInner:
    def __init__(self):
        self._playwright = types.SimpleNamespace(stop=lambda: _disposed.append("inner"))


server._dispose_browser_object(_HalfStarted())
check("disposal calls stop()", _disposed, ["stop"])
server._dispose_browser_object(_OnlyInner())
check_true("disposal falls through to inner _playwright.stop()", "inner" in _disposed, _disposed)
server._dispose_browser_object(None)
print("  PASS  disposal on None is a no-op")

check("no running loop on a plain thread", server._thread_has_running_loop(), False)


async def _in_loop():
    return server._thread_has_running_loop()


check("detects a running loop inside asyncio", asyncio.run(_in_loop()), True)

_t1 = server._god_mode_pool.submit(threading.get_ident).result()
server._recycle_god_mode_pool()
_t2 = server._god_mode_pool.submit(threading.get_ident).result()
check_true("recycled pool uses a different thread", _t1 != _t2, (_t1, _t2))

_calls = []


def _tainted_once():
    _calls.append(threading.get_ident())
    if len(_calls) == 1:
        raise server.BrowserThreadTainted("camoufox left a loop behind")
    return ["recovered"]


print("  (the BrowserThreadTainted traceback below is the deliberate test input)")
_out = server._browser_call("browser_open", _tainted_once)
check("taint -> recycle -> retry recovers", _out, ["recovered"])
check("retried exactly once", len(_calls), 2)
check_true("retry ran on a fresh thread", _calls[0] != _calls[1], _calls)

_calls.clear()


def _plain_fail():
    _calls.append(1)
    raise ValueError("ordinary failure")


_r = server._browser_call("browser_open", _plain_fail)
check("ordinary failure is reported, not retried", _r.get("error_type"), "ValueError")
check("no retry for ordinary failures", len(_calls), 1)

print("\n[Browser] Camoufox.start() RETURNS the browser — do not call new_page() on the wrapper")
# Regression: Camoufox subclasses Playwright's sync context manager, so start() is
# __enter__() and hands back self.browser. The first version discarded that return
# value and called .new_page() on the Camoufox object itself, which fails with
# "'Camoufox' object has no attribute 'new_page'" — a bug that only became reachable
# once the GTK libraries let Camoufox launch at all.


VIEWPORT_PROTOCOL_ERROR = (
    'Browser.new_page: Protocol error (Browser.setDefaultViewport): Found property '
    '"<root>.viewport.isMobile" - false which is not described in this scheme'
)


class _FakeCamoufoxBrowser:
    """Mimics camoufox 0.4.11 + playwright 1.61: any explicit viewport is rejected.

    A plain new_page() applies Playwright's default 1280x720 viewport and therefore
    fails; only no_viewport=True gets through.
    """

    def __init__(self, strict_viewport=True):
        self.closed = False
        self.strict_viewport = strict_viewport
        self.opened_with = None

    def new_page(self, no_viewport=False, **kw):
        if self.strict_viewport and not no_viewport:
            raise RuntimeError(VIEWPORT_PROTOCOL_ERROR)
        self.opened_with = "no_viewport" if no_viewport else "default"
        return FakePage()

    def new_context(self, no_viewport=False, **kw):
        if self.strict_viewport and not no_viewport:
            raise RuntimeError(VIEWPORT_PROTOCOL_ERROR)
        self.opened_with = "context"
        return _FakeCamoufoxBrowser(strict_viewport=False)

    def close(self):
        self.closed = True


def _install_fake_camoufox(start_returns, has_browser_attr=False):
    """Stub camoufox.sync_api.Camoufox with a controllable start() contract."""
    holder = {}

    class _Camoufox:
        def __init__(self, **kw):
            holder["kwargs"] = kw
            if has_browser_attr:
                self.browser = start_returns

        def start(self):
            return start_returns

        def stop(self):
            holder["stopped"] = True

    _stub("camoufox")
    _stub("camoufox.sync_api", Camoufox=_Camoufox)
    sys.modules["camoufox"].sync_api = sys.modules["camoufox.sync_api"]
    _stub("playwright")
    _stub("playwright.sync_api",
          sync_playwright=lambda: (_ for _ in ()).throw(
              AssertionError("must not fall back to Chromium when Camoufox works")))
    sys.modules["playwright"].sync_api = sys.modules["playwright.sync_api"]
    return holder


# 1. start() returns the browser -> that object is used, no Chromium fallback
_fake_browser = _FakeCamoufoxBrowser()
_h = _install_fake_camoufox(_fake_browser)
server._browser_reset_state()
_page = server._ensure_browser(headful=True)
check("camoufox engine selected", server._browser_engine, "camoufox")
check_true("page came from the returned browser", isinstance(_page, FakePage), _page)
check_true("browser retained for teardown", server._browser_context is _fake_browser)

# 2. start() returns None but sets .browser -> still works
_fake2 = _FakeCamoufoxBrowser()
_install_fake_camoufox(None, has_browser_attr=False)
sys.modules["camoufox.sync_api"].Camoufox = type(
    "_C2", (), {
        "__init__": lambda s, **k: setattr(s, "browser", _fake2),
        "start": lambda s: None,
        "stop": lambda s: None,
    })
server._browser_reset_state()
_page2 = server._ensure_browser(headful=True)
check_true("falls back to the .browser attribute", isinstance(_page2, FakePage), _page2)
check_true("that browser retained", server._browser_context is _fake2)

# 3. start() returns something with no new_page() -> clear error, not AttributeError
_install_fake_camoufox(object())
server._browser_reset_state()
try:
    server._ensure_browser(headful=True)
    check_true("wrong start() shape is rejected", False, "no exception raised")
except AssertionError:
    # the Chromium fallback guard fired, which means Camoufox was correctly rejected
    print("  PASS  wrong start() shape rejected, then fell through to Chromium")
except Exception as _exc:
    check_true("wrong start() shape gives an explanatory error",
               "new_page" in str(_exc), _exc)

print("\n[Browser] a Camoufox viewport protocol error must not cost us stealth")
# Regression: playwright 1.61 sends `isMobile` inside Browser.setDefaultViewport,
# which camoufox 0.4.11's Firefox build rejects. A plain new_page() applies
# Playwright's DEFAULT 1280x720 viewport and therefore fails, which sent the session
# to Chromium — silently losing anti-bot stealth over a version mismatch.
_strict = _FakeCamoufoxBrowser(strict_viewport=True)
_install_fake_camoufox(_strict)
server._browser_reset_state()
_page3 = server._ensure_browser(headful=True)
check("stays on camoufox despite the viewport error", server._browser_engine, "camoufox")
check("opened with no_viewport, not a forced viewport", _strict.opened_with, "no_viewport")
check_true("got a real page", isinstance(_page3, FakePage), _page3)

print("\n[Browser] and it still works where an explicit viewport is fine")
_lax = _FakeCamoufoxBrowser(strict_viewport=False)
_install_fake_camoufox(_lax)
server._browser_reset_state()
server._ensure_browser(headful=True)
check("no_viewport is preferred even when unnecessary", _lax.opened_with, "no_viewport")

print("\n[Browser] every strategy failing gives an actionable error")


class _AllBroken:
    def new_page(self, **kw):
        raise RuntimeError(VIEWPORT_PROTOCOL_ERROR)

    def new_context(self, **kw):
        raise RuntimeError(VIEWPORT_PROTOCOL_ERROR)


try:
    server._camoufox_new_page(_AllBroken())
    check_true("exhausted strategies raise", False, "no exception")
except RuntimeError as _exc:
    check_true("names every attempt", str(_exc).count("->") >= 3, _exc)
    check_true("suggests the real cause",
               "mismatched pair" in str(_exc) or "pinning playwright" in str(_exc), _exc)

server._browser_reset_state()
for _m in ("camoufox", "camoufox.sync_api", "playwright", "playwright.sync_api"):
    sys.modules.pop(_m, None)

print("\n[Browser] unlabelled elements must still be distinguishable")
# Measured live on Hacker News: ~20 of 147 indexed elements had no text at all and
# every one rendered as an indistinguishable "[n] <a>", which an agent cannot act on.
_state = {
    "elements": [
        {"ref": 1, "tag": "a", "type": None, "label": "",
         "href": "https://news.ycombinator.com/vote?id=1&how=up",
         "disabled": False, "checked": None, "box": [0, 0, 10, 10]},
        {"ref": 2, "tag": "button", "type": None, "label": "", "href": None,
         "disabled": False, "checked": None, "box": [0, 0, 10, 10]},
        {"ref": 3, "tag": "a", "type": None, "label": "Real Label",
         "href": "https://x.test/p",
         "disabled": False, "checked": None, "box": [0, 0, 10, 10]},
    ],
    "url": "https://news.ycombinator.com/", "title": "HN",
    "scroll_y": 0, "page_height": 1284, "viewport": [1280, 800],
}
_rendered = server._render_state(_state)
check_true("unlabelled link shows its target",
           "/vote?id=1&how=up" in _rendered, _rendered)
check_true("host stripped from the hint",
           "https://news.ycombinator.com/vote" not in _rendered, _rendered)
check_true("unlabelled non-link says so explicitly", "no label" in _rendered, _rendered)
check_true("labelled elements unchanged", '"Real Label"' in _rendered, _rendered)

print("\n[Extraction] form widgets are stripped as boilerplate")
# DuckDuckGo's HTML endpoint (SERP tier 3, which answers nearly every search) puts its
# region and time filters in <select>, so every result arrived behind ~60 lines of
# country names — inflating word_count and burying the answer.
for _tag in ("select", "option", "datalist"):
    check_true(f"<{_tag}> is boilerplate", _tag in server.BOILERPLATE_TAGS)
check_true("real content tags are NOT stripped",
           not ({"p", "div", "table", "a", "h1"} & server.BOILERPLATE_TAGS),
           server.BOILERPLATE_TAGS)

print("\n" + "=" * 62)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("ALL CHECKS PASSED")
