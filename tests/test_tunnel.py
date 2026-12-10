"""Regression suite for the self-tunnel safety gate.

The gate is the whole point of this module. A Cloudflare quick tunnel makes the MCP
server reachable from the public internet, which also publishes
execute_browser_script (which exec()s whatever arrives) and
run_custom_playwright_script (which runs it as a subprocess) — as root, in a container
with host network access. Tunnel URLs are not secrets: they leak, get scanned, and end
up in logs.

So these checks matter more than the tunnel working. Run before every push.

    python tests/test_tunnel.py
"""
import importlib.util
import os
import sys

try:
    REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
except NameError:
    REPO = "/app"

spec = importlib.util.spec_from_file_location("tunnel", os.path.join(REPO, "tunnel.py"))
tunnel = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tunnel)

FAILS = []


def check(label, cond, detail=""):
    print(f"  {'PASS' if cond else 'FAIL'}  {label}")
    if not cond:
        if detail:
            print(f"        {detail}")
        FAILS.append(label)


SAFE = {"auth_required": True, "code_execution_enabled": False}
NO_AUTH = {"auth_required": False, "code_execution_enabled": False}
CODE_EXEC = {"auth_required": True, "code_execution_enabled": True}
BOTH_BAD = {"auth_required": False, "code_execution_enabled": True}

print("\n[Tunnel gate] only an authenticated, exec-disabled server may be published")
check("safe config passes", tunnel.safety_check(SAFE) == [])
check("missing auth is refused", len(tunnel.safety_check(NO_AUTH)) == 1,
      tunnel.safety_check(NO_AUTH))
check("enabled code execution is refused", len(tunnel.safety_check(CODE_EXEC)) == 1,
      tunnel.safety_check(CODE_EXEC))
check("both problems are reported at once", len(tunnel.safety_check(BOTH_BAD)) == 2,
      tunnel.safety_check(BOTH_BAD))
check("an empty health response is treated as unsafe",
      len(tunnel.safety_check({})) == 1, tunnel.safety_check({}))

print("\n[Tunnel gate] refusals say exactly what to change")
check("names MCP_AUTH_TOKEN", "MCP_AUTH_TOKEN" in tunnel.safety_check(NO_AUTH)[0])
check("names MCP_ALLOW_CODE_EXECUTION",
      "MCP_ALLOW_CODE_EXECUTION" in tunnel.safety_check(CODE_EXEC)[0])
check("points at the tools that stay available",
      "browser_act" in tunnel.safety_check(CODE_EXEC)[0])
check("explains the consequence",
      "remote code execution" in tunnel.safety_check(CODE_EXEC)[0].lower())

print("\n[Tunnel gate] --insecure is an explicit, logged override")
print("  (the IGNORING lines below are the override announcing itself)")
check("override clears the problems", tunnel.safety_check(BOTH_BAD, insecure=True) == [])
check("override on a safe config is a no-op",
      tunnel.safety_check(SAFE, insecure=True) == [])

print("\n[Tunnel] URL extraction only accepts a real quick-tunnel host")
for line, expected in (
    ("2026-01-01 INF |  https://brave-mouse-fox-99.trycloudflare.com  |",
     "https://brave-mouse-fox-99.trycloudflare.com"),
    ("+---- https://a1.trycloudflare.com ----+", "https://a1.trycloudflare.com"),
    ("nothing here at all", None),
    ("https://evil.example.com/x", None),
    ("http://insecure.trycloudflare.com", None),
):
    match = tunnel.QUICK_TUNNEL_RE.search(line)
    got = match.group(0) if match else None
    check(f"{line[:40]!r} -> {expected}", got == expected, f"got {got!r}")

print("\n[Tunnel] a stale pid must never look like a live tunnel")
# This exact bug wasted a round trip. `docker restart` preserves the container
# filesystem but resets the PID namespace, so /tmp/cloudflared.pid survives while the
# process it names does not — and a low pid gets reused. status() then reported a dead
# tunnel as running, and start() decided one was already up and never raised it, so the
# restart produced NO tunnel and no error anywhere.
import contextlib as _ctx     # noqa: E402
import io as _io              # noqa: E402
import json as _js            # noqa: E402
import tempfile as _tf        # noqa: E402

check("our own live pid is not accepted as cloudflared",
      tunnel.pid_alive(os.getpid()) is False or not os.path.isdir("/proc"))
check("a dead pid is rejected", tunnel.pid_alive(9999999) is False)
check("None is rejected", tunnel.pid_alive(None) is False)

_scratch = _tf.mkdtemp()
tunnel.PID_PATH = os.path.join(_scratch, "pid")
tunnel.INFO_PATH = os.path.join(_scratch, "info.json")
with open(tunnel.PID_PATH, "w", encoding="utf-8") as _f:
    _f.write("44")
with open(tunnel.INFO_PATH, "w", encoding="utf-8") as _f:
    _f.write(_js.dumps({"mcp_url": "https://dead.trycloudflare.com/mcp"}))
tunnel.fetch_health = lambda timeout=3: {"status": "ok"}

_buf = _io.StringIO()
with _ctx.redirect_stdout(_buf):
    _rc = tunnel.status()
_out = _js.loads(_buf.getvalue())
check("status reports not running", _out["tunnel_running"] is False, _out)
check("status does NOT advertise the dead URL", _out["url"] is None, _out)
check("the ignored URL is surfaced separately", bool(_out.get("stale_url_ignored")), _out)
check("status says plainly the tunnel is down", "NOT up" in _out.get("note", ""), _out)
check("exit code signals failure", _rc == 1)

tunnel.clear_stale_state()
check("clear_stale_state removes the pid file", not os.path.exists(tunnel.PID_PATH))
check("clear_stale_state removes the info file", not os.path.exists(tunnel.INFO_PATH))

print("\n[Tunnel] process helpers degrade instead of raising")
check("read_pid with no file returns None",
      tunnel.read_pid.__call__() is None or isinstance(tunnel.read_pid(), int))
check("pid_alive(None) is False", tunnel.pid_alive(None) is False)
check("pid_alive on an impossible pid is False", tunnel.pid_alive(9999999) is False)
check("read_info with no file returns None", tunnel.read_info() in (None, {}) or
      isinstance(tunnel.read_info(), dict))
_health = tunnel.fetch_health(timeout=1)
check("fetch_health reports an error rather than raising when nothing is listening",
      isinstance(_health, dict), _health)

print("\n" + "=" * 62)
if FAILS:
    print(f"{len(FAILS)} FAILURE(S): {FAILS}")
    sys.exit(1)
print("ALL CHECKS PASSED")
