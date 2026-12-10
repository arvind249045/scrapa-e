"""Self-tunnelling for the MCP container — expose it publicly, briefly, safely.

Uses a Cloudflare quick tunnel, which needs no account and no config: it prints an
ephemeral https://<random>.trycloudflare.com URL that proxies to localhost:8000. That
suits a short-lived "open it, connect, close it" session far better than a permanent
tunnel with credentials to manage.

    docker exec scraper-mcp python /app/tunnel.py start
    docker exec scraper-mcp python /app/tunnel.py status
    docker exec scraper-mcp python /app/tunnel.py stop

Or set ENABLE_TUNNEL=1 to raise one at container boot.

WHY THERE IS A SAFETY GATE
Publishing this server publicly also publishes execute_browser_script (which exec()s
whatever arrives) and run_custom_playwright_script (which runs it as a subprocess) —
as root, in a container with host network access. A tunnel URL is not a secret: they
leak, get scanned, and end up in logs.

So `start` refuses unless the LIVE server reports both:
  * auth_required = true            (MCP_AUTH_TOKEN is set)
  * code_execution_enabled = false  (MCP_ALLOW_CODE_EXECUTION=0)

It asks the running server via /health rather than reading its own environment,
because the server's configuration was fixed when IT booted — this process's env says
nothing about what is actually being served.

--insecure overrides the gate. Do not use it on a public tunnel.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

HEALTH_URL = os.environ.get("MCP_HEALTH_URL", "http://localhost:8000/health")
LOCAL_TARGET = os.environ.get("MCP_TUNNEL_TARGET", "http://localhost:8000")
LOG_PATH = "/tmp/cloudflared.log"
PID_PATH = "/tmp/cloudflared.pid"
# Written where the repo is bind-mounted, so the host can read the URL off disk.
INFO_PATH = os.environ.get("MCP_TUNNEL_INFO", "/app/tunnel.json")

QUICK_TUNNEL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com")


def log(message):
    print(f"[tunnel] {message}", flush=True)


# --------------------------------------------------------------------- health
def fetch_health(timeout=3):
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}


def wait_for_server(timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        health = fetch_health()
        if not health.get("_error"):
            return health
        time.sleep(2)
    return None


def safety_check(health, insecure=False):
    """Return a list of reasons the tunnel must not be raised."""
    problems = []
    if not health.get("auth_required"):
        problems.append(
            "MCP_AUTH_TOKEN is NOT set, so anyone with the tunnel URL can call every "
            "tool. Set it in docker-compose.yml and restart the container."
        )
    if health.get("code_execution_enabled"):
        problems.append(
            "MCP_ALLOW_CODE_EXECUTION is not 0, so execute_browser_script and "
            "run_custom_playwright_script would be exposed. Those exec() arbitrary "
            "code as root — publishing them is remote code execution. Set it to 0 "
            "and restart; browser_observe/browser_act keep working without it."
        )
    if insecure and problems:
        for problem in problems:
            log(f"IGNORING (--insecure): {problem}")
        return []
    return problems


# --------------------------------------------------------------------- process
def read_pid():
    try:
        with open(PID_PATH, encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def pid_alive(pid):
    """Is this pid a LIVE cloudflared?

    Checking existence alone is not enough, and getting that wrong cost a whole round
    trip. `docker restart` preserves the container filesystem but resets the PID
    namespace, so /tmp/cloudflared.pid survives while the process it names does not —
    and a low pid like 44 is very likely reused by something unrelated in the fresh
    container. That made status() report a dead tunnel as running, and worse, made
    start() decide a tunnel was already up and skip raising one, so a restart produced
    no tunnel at all with no error anywhere.

    So confirm the process is actually cloudflared, not merely that something answers
    to that pid.
    """
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"cloudflared" in f.read().lower()
    except FileNotFoundError:
        return False
    except Exception:
        # No /proc (non-Linux). Existence is the best signal available.
        return True


def clear_stale_state():
    """Drop pid/info files left by a previous container run."""
    for path in (PID_PATH, INFO_PATH):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


def read_info():
    try:
        with open(INFO_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def extract_url(timeout=45):
    """Poll cloudflared's log for the quick-tunnel URL it prints on startup."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with open(LOG_PATH, encoding="utf-8", errors="ignore") as f:
                match = QUICK_TUNNEL_RE.search(f.read())
                if match:
                    return match.group(0)
        except FileNotFoundError:
            pass
        time.sleep(1)
    return None


# ----------------------------------------------------------------- commands
def start(insecure=False, wait=False):
    if not os.path.exists("/usr/local/bin/cloudflared"):
        log("ERROR: cloudflared is not installed in this image. Rebuild so the "
            "cloudflared layer runs, and check its build output.")
        return 1

    existing = read_pid()
    if pid_alive(existing):
        info = read_info() or {}
        log(f"Tunnel already running (pid {existing}). URL: {info.get('mcp_url', '?')}")
        return 0
    if existing:
        log(f"Ignoring stale pid file (pid {existing} is not a live cloudflared).")
        clear_stale_state()

    health = wait_for_server() if wait else fetch_health()
    if health is None or health.get("_error"):
        log(f"ERROR: the MCP server is not answering on {HEALTH_URL} "
            f"({(health or {}).get('_error')}). Start the container first.")
        return 1

    problems = safety_check(health, insecure=insecure)
    if problems:
        log("REFUSING to open a public tunnel:")
        for problem in problems:
            log(f"  - {problem}")
        log("Re-run with --insecure only if you genuinely accept the above.")
        return 2

    log(f"Starting Cloudflare quick tunnel to {LOCAL_TARGET} ...")
    with open(LOG_PATH, "w", encoding="utf-8") as logfile:
        process = subprocess.Popen(
            ["/usr/local/bin/cloudflared", "tunnel", "--no-autoupdate",
             "--url", LOCAL_TARGET],
            stdout=logfile, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    with open(PID_PATH, "w", encoding="utf-8") as f:
        f.write(str(process.pid))

    url = extract_url()
    if not url:
        log("ERROR: cloudflared did not report a URL. Last log lines:")
        try:
            with open(LOG_PATH, encoding="utf-8", errors="ignore") as f:
                for line in f.read().splitlines()[-20:]:
                    log(f"    {line}")
        except Exception:
            pass
        stop()
        return 1

    info = {
        "url": url,
        "mcp_url": f"{url}/mcp",
        "sse_url": f"{url}/sse",
        "health_url": f"{url}/health",
        "pid": process.pid,
        "auth_required": bool(health.get("auth_required")),
        "code_execution_enabled": bool(health.get("code_execution_enabled")),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    try:
        with open(INFO_PATH, "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
    except Exception as exc:
        log(f"(could not write {INFO_PATH}: {exc})")

    log("=" * 68)
    log("TUNNEL UP")
    log(f"  MCP (streamable-HTTP) : {info['mcp_url']}")
    log(f"  health (no auth)      : {info['health_url']}")
    log(f"  auth required         : {info['auth_required']}")
    log(f"  code execution        : {'ENABLED' if info['code_execution_enabled'] else 'disabled'}")
    log("")
    log("  This URL is PUBLIC. Anyone who learns it can reach the server, so the")
    log("  bearer token is the only thing protecting it. Close the tunnel when done:")
    log("      docker exec scraper-mcp python /app/tunnel.py stop")
    log("=" * 68)
    return 0


def stop():
    pid = read_pid()
    if not pid_alive(pid):
        log("No tunnel is running.")
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                if not pid_alive(pid):
                    break
                time.sleep(0.25)
            if pid_alive(pid):
                os.kill(pid, signal.SIGKILL)
            log(f"Tunnel stopped (pid {pid}).")
        except Exception as exc:
            log(f"Could not stop pid {pid}: {exc}")
    for path in (PID_PATH, INFO_PATH):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass
    return 0


def status():
    pid = read_pid()
    running = pid_alive(pid)
    info = read_info() or {}
    health = fetch_health()
    out = {
        "tunnel_running": running,
        "pid": pid if running else None,
        # Only report a URL when the tunnel is actually up. Reporting one from a stale
        # info file is worse than reporting none: it looks authoritative and sends
        # whoever reads it off to an endpoint that answers HTTP 530.
        "url": info.get("mcp_url") if running else None,
        "started_at": info.get("started_at") if running else None,
        "cloudflared_installed": os.path.exists("/usr/local/bin/cloudflared"),
        "server_health": health,
    }
    if not running and (pid or info):
        out["note"] = (
            "Stale state from a previous container run was found and ignored — the "
            "tunnel is NOT up. Run `tunnel.py start` to raise one."
        )
        out["stale_url_ignored"] = info.get("mcp_url")
    print(json.dumps(out, indent=2))
    return 0 if running else 1


def main(argv):
    args = set(argv[1:])
    insecure = "--insecure" in args
    wait = "--wait" in args
    command = next((a for a in argv[1:] if not a.startswith("-")), "status")

    if command == "start":
        return start(insecure=insecure, wait=wait)
    if command == "stop":
        return stop()
    if command == "status":
        return status()
    log(f"Unknown command {command!r}. Use start | stop | status.")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
