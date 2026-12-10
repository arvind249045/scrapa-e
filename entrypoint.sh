#!/bin/bash
# The virtual display exists ONLY for watchable browser automation (browser_open /
# browser_act, viewable over noVNC on :6080). No scraping tool needs it — every
# fetcher runs headless.
#
# Note the deliberate absence of `set -e`. Previously any failure in the display
# stack killed the container, which took the ENTIRE SCRAPING API down with it over
# a feature scraping does not use. Now the display is best-effort: if it fails,
# browser automation degrades and everything else keeps serving.

DISPLAY_NUM="${DISPLAY_NUM:-99}"
SCREEN_GEOMETRY="${SCREEN_GEOMETRY:-1920x1080x24}"
ENABLE_VIRTUAL_DISPLAY="${ENABLE_VIRTUAL_DISPLAY:-1}"
export DISPLAY=":${DISPLAY_NUM}"

log() { echo "[entrypoint] $*"; }

start_display_stack() {
  log "Cleaning up stale X locks..."
  rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" 2>/dev/null

  log "Starting Xvfb on ${DISPLAY} (${SCREEN_GEOMETRY})..."
  Xvfb "${DISPLAY}" -screen 0 "${SCREEN_GEOMETRY}" &
  XVFB_PID=$!

  # Wait for the display to accept connections rather than sleeping blindly.
  if command -v xdpyinfo >/dev/null 2>&1; then
    for _ in $(seq 1 20); do
      if xdpyinfo -display "${DISPLAY}" >/dev/null 2>&1; then break; fi
      sleep 0.25
    done
    if ! xdpyinfo -display "${DISPLAY}" >/dev/null 2>&1; then
      log "WARNING: Xvfb is running but ${DISPLAY} is not responding."
    fi
  else
    log "xdpyinfo not installed — falling back to a fixed wait."
    sleep 2
  fi
  if ! kill -0 "${XVFB_PID}" 2>/dev/null; then
    log "ERROR: Xvfb died on startup."
    return 1
  fi

  log "Starting fluxbox..."
  fluxbox -display "${DISPLAY}" >/dev/null 2>&1 &

  log "Starting x11vnc..."
  if ! x11vnc -display "${DISPLAY}" -nopw -forever -shared -bg -quiet; then
    log "WARNING: x11vnc failed — the browser will run but you cannot watch it."
  fi

  # The API binds $PORT. On Railway that is 6080 too, and noVNC grabbing it first made
  # the server die with "address already in use" on every boot. The API always wins
  # the port; noVNC moves aside (Railway exposes one public port, so it was never
  # reachable there anyway).
  NOVNC_PORT="${NOVNC_PORT:-6080}"
  if [ "${NOVNC_PORT}" = "${PORT:-8000}" ]; then
    NOVNC_PORT=6081
  fi
  log "Starting noVNC on :${NOVNC_PORT}..."
  websockify --web /usr/share/novnc "${NOVNC_PORT}" localhost:5900 >/dev/null 2>&1 &

  log "Display stack ready. Watch browser automation at http://<host>:${NOVNC_PORT}/vnc.html"
  return 0
}

if [ "${ENABLE_VIRTUAL_DISPLAY}" = "1" ]; then
  if start_display_stack; then
    log "Virtual display OK — visual browser automation available."
  else
    log "WARNING: virtual display unavailable. Scraping is UNAFFECTED;"
    log "         browser_open must be called with headful=false."
  fi
else
  log "ENABLE_VIRTUAL_DISPLAY=0 — skipping display stack (scraping only)."
fi

# ---------------------------------------------------------------------------
# Optional self-tunnelling (ENABLE_TUNNEL=1)
# ---------------------------------------------------------------------------
# The token MUST be settled here, before the server starts: server.py reads
# MCP_AUTH_TOKEN once at import and builds its middleware from it, so a token
# exported after boot would have no effect and the tunnel would be wide open.
if [ "${ENABLE_TUNNEL:-0}" = "1" ]; then
  if [ -z "${MCP_AUTH_TOKEN:-}" ]; then
    MCP_AUTH_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(32))')"
    export MCP_AUTH_TOKEN
    log "ENABLE_TUNNEL=1 and no MCP_AUTH_TOKEN was set — generated one."
    log "  MCP_AUTH_TOKEN=${MCP_AUTH_TOKEN}"
    log "  Send it as:  Authorization: Bearer ${MCP_AUTH_TOKEN}"
  else
    log "ENABLE_TUNNEL=1 using the MCP_AUTH_TOKEN from the environment."
  fi

  if [ "${MCP_ALLOW_CODE_EXECUTION:-1}" != "0" ]; then
    if [ "${TUNNEL_ALLOW_CODE_EXECUTION:-0}" = "1" ]; then
      log "WARNING: exposing arbitrary code execution on a PUBLIC tunnel because"
      log "         TUNNEL_ALLOW_CODE_EXECUTION=1. This is remote code execution as"
      log "         root for anyone who learns the URL."
    else
      export MCP_ALLOW_CODE_EXECUTION=0
      log "Forcing MCP_ALLOW_CODE_EXECUTION=0 for the tunnel — publishing exec() tools"
      log "  is remote code execution. browser_observe/browser_act still work."
      log "  Override with TUNNEL_ALLOW_CODE_EXECUTION=1 if you really mean it."
    fi
  fi

  # tunnel.py's gate independently refuses to publish a server with code execution
  # enabled. When the operator has deliberately opted into that above, the gate has
  # to be told, or ENABLE_TUNNEL=1 would come up with no tunnel at all and no obvious
  # reason why.
  # A container restart always kills the old cloudflared, but its pid file (in /tmp,
  # which survives a restart) and tunnel.json (on the bind mount, which survives
  # everything) do not go away. Clear them so a reused pid can never be mistaken for a
  # live tunnel.
  rm -f /tmp/cloudflared.pid /app/tunnel.json 2>/dev/null

  TUNNEL_ARGS="start --wait"
  if [ "${TUNNEL_ALLOW_CODE_EXECUTION:-0}" = "1" ]; then
    TUNNEL_ARGS="${TUNNEL_ARGS} --insecure"
    log "Passing --insecure to tunnel.py, since code execution was deliberately kept on."
  fi

  # Backgrounded: it waits for the server's /health to answer, then raises the
  # tunnel. Must not block the exec below, or the server never starts.
  # shellcheck disable=SC2086
  ( python /app/tunnel.py ${TUNNEL_ARGS} 2>&1 | while IFS= read -r line; do
      echo "$line"
    done ) &
fi

# ---------------------------------------------------------------------------
# Optional Tailscale egress (TS_AUTHKEY + TS_EXIT_NODE)
# ---------------------------------------------------------------------------
# Railway gives no TUN device, so tailscaled runs in userspace mode and serves a
# local HTTP + SOCKS5 proxy. server.py sends every scrape through it, which puts the
# traffic out through the chosen exit node: an Indian IP for sites like GeM that
# refuse foreign datacenter ranges. Inbound MCP traffic is untouched.
#
# Placed after the tunnel block on purpose: cloudflared is already forked by now,
# so it never inherits the proxy variables exported below.
#
# Best-effort like every optional feature here: if Tailscale cannot come up, the
# server still starts and scrapes directly, and says so loudly. Set TS_REQUIRED=1 to
# refuse to start instead, for when a direct scrape would be worse than none.
TS_PROXY_ADDR="127.0.0.1:1055"
TS_SOCK="/tmp/tailscaled.sock"
if [ -n "${TS_AUTHKEY:-}" ]; then
  ts_ok=0
  if ! command -v tailscaled >/dev/null 2>&1; then
    log "WARNING: TS_AUTHKEY is set but tailscaled is not in this image."
  else
    # Smaller packets, for exit nodes on mobile data. Every scrape's TCP connection
    # starts inside tailscaled's own network stack, and its MTU sets how large the
    # segments the target site sends back are. At the default (1280, plus WireGuard's
    # 80 bytes) some mobile networks drop the wrapped packets: handshakes get through,
    # full-size replies vanish, and requests time out while the phone still shows
    # Connected. 1200 keeps the wrapped packet at 1280, the minimum every IPv6 path
    # must carry. Override with TS_DEBUG_MTU.
    export TS_DEBUG_MTU="${TS_DEBUG_MTU:-1200}"
    log "Starting tailscaled (userspace networking, MTU ${TS_DEBUG_MTU}, proxy on ${TS_PROXY_ADDR})..."
    tailscaled --tun=userspace-networking --state=mem: --socket="${TS_SOCK}" \
      --socks5-server="${TS_PROXY_ADDR}" --outbound-http-proxy-listen="${TS_PROXY_ADDR}" \
      >/tmp/tailscaled.log 2>&1 &
    for _ in $(seq 1 20); do [ -S "${TS_SOCK}" ] && break; sleep 0.5; done

    # Log in first, THEN choose the exit node. A node that has never logged in has no
    # netmap yet, so `up --exit-node=<machine name>` cannot resolve the name and fails
    # at once. `tailscale set` after login can. Tailscale's own output is echoed so a
    # failure says why, instead of only that it happened.
    #
    # --accept-dns=false: with an exit node, tailscaled otherwise sends every hostname
    # lookup to the exit node itself, and an Android phone answers those unreliably.
    # Resolving in the container is fine; only the connection has to leave from India.
    ts_out="$(tailscale --socket="${TS_SOCK}" up --authkey="${TS_AUTHKEY}" \
      --hostname="${TS_HOSTNAME:-scrapa-railway}" --accept-dns=false --timeout=60s 2>&1)"
    ts_rc=$?
    [ -n "${ts_out}" ] && printf '%s\n' "${ts_out}" | sed 's/^/[tailscale] /'

    if [ "${ts_rc}" -ne 0 ]; then
      log "WARNING: 'tailscale up' failed (exit ${ts_rc}). Check that TS_AUTHKEY is valid, unexpired and reusable."
    elif [ -z "${TS_EXIT_NODE:-}" ]; then
      log "WARNING: TS_EXIT_NODE is not set. Joined the tailnet, but internet traffic will NOT use an exit node."
    else
      set_out="$(tailscale --socket="${TS_SOCK}" set --exit-node="${TS_EXIT_NODE}" 2>&1)"
      set_rc=$?
      [ -n "${set_out}" ] && printf '%s\n' "${set_out}" | sed 's/^/[tailscale] /'
      if [ "${set_rc}" -ne 0 ]; then
        log "WARNING: could not use ${TS_EXIT_NODE} as the exit node (exit ${set_rc}). Is it online and approved as an exit node?"
      else
        # Each attempt probes by IP (proves the route through the exit node) and by
        # hostname (proves DNS too), so a failure says which half broke. Retried because
        # the first seconds after login run over a DERP relay while the direct path to
        # the exit node is still being found.
        egress_ip=""; egress_cc=""; route_ok=0
        for attempt in 1 2 3 4; do
          trace_ip="$(curl -s -m 10 -x "http://${TS_PROXY_ADDR}" https://1.1.1.1/cdn-cgi/trace)"
          [ -n "${trace_ip}" ] && route_ok=1
          trace="$(curl -s -m 10 -x "http://${TS_PROXY_ADDR}" https://www.cloudflare.com/cdn-cgi/trace)"
          if [ -n "${trace}" ]; then
            egress_ip="$(printf '%s\n' "${trace}" | sed -n 's/^ip=//p')"
            egress_cc="$(printf '%s\n' "${trace}" | sed -n 's/^loc=//p')"
            break
          fi
          if [ -n "${trace_ip}" ]; then route_state="works"; else route_state="failed"; fi
          log "Egress probe ${attempt}/4: by IP ${route_state}, by hostname failed. Retrying in 5s..."
          sleep 5
        done
        if [ -n "${egress_ip}" ]; then
          ts_ok=1
          log "Tailscale up. Scrapes now leave from ${egress_ip} (${egress_cc:-country unknown}) via ${TS_EXIT_NODE}."
        elif [ "${route_ok}" = "1" ]; then
          log "WARNING: traffic reaches the internet through ${TS_EXIT_NODE}, but hostnames do not resolve through the proxy."
        else
          log "WARNING: Tailscale is up and ${TS_EXIT_NODE} is set, but nothing came back through the proxy."
        fi
      fi
    fi

    if [ "${ts_ok}" != "1" ] && [ -s /tmp/tailscaled.log ]; then
      log "Last tailscaled log lines:"
      tail -n 15 /tmp/tailscaled.log | sed 's/^/[tailscaled] /'
    fi
  fi

  if [ "${ts_ok}" = "1" ]; then
    # SCRAPA_EGRESS_PROXY is what server.py hands to the fetchers and browser launches.
    # The standard variables cover requests/httpx/curl inside saved and custom scripts.
    export SCRAPA_EGRESS_PROXY="http://${TS_PROXY_ADDR}"
    export HTTP_PROXY="${SCRAPA_EGRESS_PROXY}" HTTPS_PROXY="${SCRAPA_EGRESS_PROXY}"
    export http_proxy="${SCRAPA_EGRESS_PROXY}" https_proxy="${SCRAPA_EGRESS_PROXY}"
    export NO_PROXY="localhost,127.0.0.1,::1" no_proxy="localhost,127.0.0.1,::1"
  elif [ "${TS_REQUIRED:-0}" = "1" ]; then
    log "ERROR: TS_REQUIRED=1 and Tailscale egress is not working. Refusing to start."
    exit 1
  else
    log "WARNING: Tailscale egress unavailable. Scraping DIRECTLY from the datacenter IP."
  fi
fi
# The server executes user-submitted scripts, so the auth key must not be readable
# from inside it. tailscaled already holds what it needs in memory.
unset TS_AUTHKEY

log "Starting MCP server..."
exec python server.py
