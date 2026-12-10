# ---- Full Scrapling MCP Server ----
# Uses scrapling[all] with browser binaries for StealthyFetcher, DynamicFetcher, etc.
#
# LAYER ORDER IS LOAD-BEARING. `RUN scrapling install` downloads Chromium and
# Camoufox — hundreds of megabytes, ~10-15 minutes. Docker invalidates every layer
# AFTER any layer that changes, so touching the apt block below forces those
# browsers to be re-downloaded from scratch.
#
# Rule: anything you expect to edit goes BELOW `scrapling install`, never above it.
FROM python:3.12-slim

WORKDIR /app

# System deps for scrapling, curl_cffi, lxml, and browser engines
# ⚠️  DO NOT EDIT THIS BLOCK for small additions — add a new RUN below
#     `scrapling install` instead, or you pay the full browser re-download.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        gcc \
        g++ \
        libcurl4-openssl-dev \
        libssl-dev \
        libxml2-dev \
        libxslt1-dev \
        ca-certificates \
        # Browser runtime deps (Chromium/Firefox via Playwright/Camoufox)
        libnss3 \
        libnspr4 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libdbus-1-3 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxrandr2 \
        libgbm1 \
        libpango-1.0-0 \
        libcairo2 \
        libasound2 \
        libatspi2.0-0 \
        libxshmfence1 \
        fonts-liberation \
        fonts-noto-color-emoji \
        xvfb \
        x11vnc \
        novnc \
        net-tools \
        fluxbox \
    && rm -rf /var/lib/apt/lists/*

# Browser stack only — kept in its own file so that pinning churn in the server
# deps cannot invalidate the browser download below.
COPY requirements-browser.txt .
RUN pip install --no-cache-dir -r requirements-browser.txt

# Install browser binaries.
# THE EXPENSIVE LAYER — everything below is cheap, everything above is not.
#
# `scrapling install` is deliberately NOT used: camoufox's CLI dropped the
# --browserforge flag that command passes, so it now fails and breaks the build.
#
# Only chromium is fetched, not playwright's full browser set. Nothing here uses
# firefox or webkit — run_custom_playwright_script even rewrites those calls to
# chromium — and skipping them saves several hundred MB of download per build.
#
# camoufox is allowed to fail without failing the build, but says so LOUDLY.
# Without it, StealthyFetcher (SERP tier 2) and stealth browser automation quietly
# degrade to Chromium, and a silent `|| true` would hide that until someone
# wondered why anti-bot bypass stopped working.
#
# Set REQUIRE_CAMOUFOX=1 to make a failed camoufox fetch FAIL THE BUILD:
#     docker compose build --build-arg REQUIRE_CAMOUFOX=1
# Default is 0 only because the fetch is currently broken and the scraping API has
# to keep shipping. Flip it to 1 the moment Camoufox is confirmed working — an image
# that silently lacks Camoufox is exactly how this went unnoticed for a whole
# deployment cycle.
ARG REQUIRE_CAMOUFOX=0
RUN set -eu; \
    # browserforge's fingerprint database FIRST. Camoufox consults it during
    # install, so updating it afterwards — as this did — cannot possibly help a
    # fetch that has already run. Untested reordering, but free.
    python -m browserforge update; \
    python -m playwright install chromium; \
    if python -m camoufox fetch; then \
        echo "camoufox browser installed OK"; \
    elif [ "$REQUIRE_CAMOUFOX" = "1" ]; then \
        echo "*** camoufox fetch FAILED and REQUIRE_CAMOUFOX=1 — failing the build ***" >&2; \
        exit 1; \
    else \
        echo "*** WARNING: camoufox fetch FAILED. StealthyFetcher and SERP tier 2 are DEAD;" >&2; \
        echo "*** browser automation degrades to detectable Chromium. Run" >&2; \
        echo "*** tests/diagnose_camoufox.py to find out why. ***" >&2; \
    fi

# ---------------------------------------------------------------------------
# Cheap layers only, from here down — ordered most-stable-first, so the things
# you edit most often invalidate the least.
# ---------------------------------------------------------------------------

# Display helper tools + Camoufox's GTK runtime.
#
# DELIBERATELY BELOW `camoufox fetch`: these are needed to LAUNCH the browser, not to
# download it, so putting them here costs ~30 seconds instead of re-downloading
# hundreds of MB of browsers. This is exactly the layer split that rule exists for.
#
# Camoufox is a Firefox fork, but the apt block above installs the CHROMIUM runtime
# set (libnss3, libgbm1, libdrm2, libcups2...). Firefox needs GTK3, and without it
# Camoufox downloads and installs perfectly, then dies at launch with:
#     XPCOMGlueLoad error for file /root/.cache/camoufox/libmozgtk.so:
#     libgtk-3.so.0: cannot open shared object file
# which reads like a broken Camoufox rather than a missing system library.
#
# The full Firefox runtime set is installed in one go, not one package per rebuild:
#   libgtk-3-0        the actual missing library (pulls gdk-pixbuf, cairo-gobject, harfbuzz)
#   libdbus-glib-1-2  Firefox's D-Bus glue; the classic second missing library
#   libxt6            X toolkit intrinsics, needed by the Firefox process
#   libx11-xcb1       X11/XCB bridge
#
# libgtk-3-0 was renamed libgtk-3-0t64 in Debian trixie. This image is bookworm
# (proved by the libasound2 above resolving), but the fallback costs nothing and
# saves a rebuild if the base image moves.
#
# xdpyinfo lets entrypoint.sh verify the display is really accepting connections
# rather than sleeping and hoping.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        x11-utils \
        curl \
        libdbus-glib-1-2 \
        libxt6 \
        libx11-xcb1 && \
    ( apt-get install -y --no-install-recommends libgtk-3-0 \
      || apt-get install -y --no-install-recommends libgtk-3-0t64 ) && \
    rm -rf /var/lib/apt/lists/*

# cloudflared, for tunnel.py's self-tunnelling. A Cloudflare quick tunnel needs no
# account and no credentials — it just prints an ephemeral trycloudflare.com URL,
# which suits short-lived "open it, connect, close it" sessions.
#
# Non-fatal by design: if the download fails, tunnelling is unavailable and
# everything else still works. Same principle as the display stack — an optional
# convenience must never be able to block a deploy of the scraping API.
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
      amd64) binary="cloudflared-linux-amd64" ;; \
      arm64) binary="cloudflared-linux-arm64" ;; \
      *)     binary="" ;; \
    esac; \
    if [ -z "$binary" ]; then \
        echo "*** WARNING: no cloudflared build for arch '$arch'; self-tunnelling unavailable ***" >&2; \
    else \
        ( curl -fsSL -o /usr/local/bin/cloudflared \
            "https://github.com/cloudflare/cloudflared/releases/latest/download/$binary" \
          && chmod +x /usr/local/bin/cloudflared \
          && /usr/local/bin/cloudflared --version ) \
        || echo "*** WARNING: cloudflared install FAILED; self-tunnelling unavailable. Run tunnel.py status to confirm. ***" >&2; \
    fi

# Tailscale, for sending scrapes out through an exit node (see entrypoint.sh).
# Static binaries from the official tarball rather than the apt repo: one curl, no
# keyring setup, and nothing above this line is touched. Non-fatal for the same
# reason as cloudflared: egress routing is optional and must never block a deploy.
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64|arm64) ;; *) arch="" ;; esac; \
    if [ -z "$arch" ]; then \
        echo "*** WARNING: no Tailscale build for this arch; exit-node egress unavailable ***" >&2; \
    else \
        ( curl -fsSL -o /tmp/ts.tgz "https://pkgs.tailscale.com/stable/tailscale_latest_${arch}.tgz" \
          && tar -xzf /tmp/ts.tgz -C /tmp \
          && mv /tmp/tailscale_*_"${arch}"/tailscale /tmp/tailscale_*_"${arch}"/tailscaled /usr/local/bin/ \
          && rm -rf /tmp/ts.tgz /tmp/tailscale_*_"${arch}" \
          && tailscale version ) \
        || echo "*** WARNING: Tailscale install FAILED; exit-node egress unavailable ***" >&2; \
    fi

# rclone, for publishing outputs to Google Drive (see mcp_drive_put in server.py).
# The .deb because the image has no unzip. Non-fatal: without it scripts keep their
# outputs on the volume and say so.
RUN set -eu; \
    arch="$(dpkg --print-architecture)"; \
    ( curl -fsSL -o /tmp/rclone.deb "https://downloads.rclone.org/rclone-current-linux-${arch}.deb" \
      && dpkg -i /tmp/rclone.deb && rm -f /tmp/rclone.deb && rclone version | head -1 ) \
    || echo "*** WARNING: rclone install FAILED; Drive publishing unavailable ***" >&2

# Server deps (mcp, uvicorn, starlette). Bumping a pin here rebuilds only this
# layer and the trivial ones after it — seconds, not a browser re-download.
COPY requirements.txt .
# Scrapling currently pulls MCP 2 first, including the separate mcp-types package.
# Downgrading only `mcp` leaves mcp-types' `mcp/types/` directory behind, which
# shadows the v1 SDK's `mcp/types.py` and crashes the server at import time. Remove
# that v2-only package explicitly before installing the pinned v1 server SDK.
RUN pip uninstall -y mcp-types && \
    pip install --no-cache-dir -r requirements.txt && \
    python -c "from mcp.server.fastmcp import FastMCP, Image; print('MCP v1 import OK')"

# Bind-mounted from the host in docker-compose.yml, so editing these needs only
# `docker restart`. Copied in as well so the image can run standalone without
# compose.
COPY server.py mcp_oauth.py tunnel.py entrypoint.sh SCRAPA_AGENT_GUIDE.md ./
COPY seed_scripts/ ./seed_scripts/
RUN chmod +x entrypoint.sh
RUN MCP_SESSIONS_DIR=/tmp/mcp-build-test python -c "import server; print('Full server import OK')"

EXPOSE 8000
EXPOSE 6080

ENV DISPLAY=:99 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Invoked through bash rather than as an executable: when the repo is bind-mounted
# over /app, the host file's permission bits win, and a missing +x would otherwise
# stop the container from starting at all.
ENTRYPOINT ["bash", "./entrypoint.sh"]
