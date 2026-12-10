"""Regression suite for the auth middleware and the code-execution kill switch.

Runs on Laptop B with no runtime deps. The single most important check here is that
the middleware does NOT buffer the response body: starlette's BaseHTTPMiddleware
does, which would break both SSE and streamable-HTTP — the two things this server
exists to serve. The middleware is therefore raw ASGI, and this suite proves the
stream passes through in separate chunks with more_body intact.

    python tests/test_auth.py
"""
import asyncio
import importlib
import os
import sys
import tempfile
import types

try:
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    REPO = "/app"

os.environ["MCP_JOBS_DIR"] = tempfile.mkdtemp(prefix="mcpjobs_")
os.environ["MCP_SESSIONS_DIR"] = tempfile.mkdtemp(prefix="mcpdatasets_")
os.environ["MCP_AUTH_TOKEN"] = "s3cret-token"
os.environ["MCP_ALLOW_CODE_EXECUTION"] = "0"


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
_stub("lxml.html", fromstring=lambda s: None, tostring=lambda *a, **k: "")
sys.modules["lxml"].html = sys.modules["lxml.html"]
_stub("markdownify", markdownify=lambda *a, **k: "")
_stub("mcp")
_stub("mcp.server")
_stub("mcp.server.fastmcp", FastMCP=_FastMCP, Image=_Image)
_stub("scrapling", Fetcher=object, StealthyFetcher=object)

sys.path.insert(0, REPO)
import server  # noqa: E402

FAILS = []


def check(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        if detail:
            print(f"        {detail}")
        FAILS.append(label)


async def _streaming_app(scope, receive, send):
    """A downstream app that streams, so buffering middleware is detectable."""
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"text/event-stream")]})
    for i in range(3):
        await send({"type": "http.response.body",
                    "body": f"chunk{i}\n".encode(), "more_body": i < 2})


def call(app, path="/mcp", auth=None):
    events = []
    headers = [(b"host", b"x")]
    if auth is not None:
        headers.append((b"authorization", auth.encode()))
    scope = {"type": "http", "path": path, "headers": headers, "client": ("1.2.3.4", 1)}

    async def send(message):
        events.append(message)

    async def receive():
        return {"type": "http.request", "body": b""}

    asyncio.run(app(scope, receive, send))
    return events


mw = server._BearerAuthMiddleware(_streaming_app, "s3cret-token")

print("\n[Auth] the correct token passes through, and streaming is preserved")
ev = call(mw, auth="Bearer s3cret-token")
check("correct token -> 200", ev[0]["status"] == 200, ev[0])
check("body arrives as 3 SEPARATE chunks (not buffered)",
      sum(1 for e in ev if e["type"] == "http.response.body") == 3, ev)
check("more_body flags intact", ev[1].get("more_body") is True, ev[1])

print("\n[Auth] everything else is refused")
for label, auth in (("no header", None), ("wrong token", "Bearer nope"),
                    ("empty bearer", "Bearer "), ("basic auth", "Basic abc"),
                    ("bare token without scheme", "s3cret-token"),
                    ("lowercase scheme", "bearer s3cret-token")):
    ev = call(mw, auth=auth)
    check(f"rejects {label} with 401", ev[0]["status"] == 401, ev[0])
check("401 carries WWW-Authenticate",
      any(k == b"www-authenticate" for k, _ in call(mw)[0]["headers"]))
check("401 body explains the fix",
      b"Authorization: Bearer" in call(mw)[1]["body"], call(mw)[1])

print("\n[Auth] /health is open, everything else is not")
check("health needs no token", call(mw, path="/health")[0]["status"] == 200)
check("/sse requires a token", call(mw, path="/sse")[0]["status"] == 401)
check("/messages requires a token", call(mw, path="/messages")[0]["status"] == 401)

print("\n[Auth] non-http scopes pass through untouched")
seen = {}


async def _lifespan_app(scope, receive, send):
    seen["type"] = scope["type"]


asyncio.run(server._BearerAuthMiddleware(_lifespan_app, "t")({"type": "lifespan"}, None, None))
check("lifespan is not blocked", seen.get("type") == "lifespan", seen)

print("\n[Kill switch] arbitrary code execution can be turned off")
check("flag read from env", server.ALLOW_CODE_EXECUTION is False)
r = server.execute_browser_script(script="import os; os.system('id')")
check("execute_browser_script refuses", r.get("error") == "code_execution_disabled", r)
check("refusal names the safe alternative", "browser_act" in r.get("message", ""), r)
r = server.run_custom_playwright_script(script_code="print(1)")
check("run_custom_playwright_script refuses",
      r.get("error") == "code_execution_disabled", r)

print("\n[Kill switch] enabled by default so nothing breaks silently")
os.environ.pop("MCP_ALLOW_CODE_EXECUTION", None)
check("default is enabled", importlib.reload(server).ALLOW_CODE_EXECUTION is True)
for value in ("0", "false", "no", "off", "OFF", "False"):
    os.environ["MCP_ALLOW_CODE_EXECUTION"] = value
    check(f"{value!r} disables it",
          importlib.reload(server).ALLOW_CODE_EXECUTION is False)
for value in ("1", "true", "yes", "anything-else"):
    os.environ["MCP_ALLOW_CODE_EXECUTION"] = value
    check(f"{value!r} leaves it enabled",
          importlib.reload(server).ALLOW_CODE_EXECUTION is True)

print("\n" + "=" * 62)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("ALL CHECKS PASSED")
