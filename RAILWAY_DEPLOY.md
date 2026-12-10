# Deploying to Railway — and what it costs you

The point of this is to stop juggling two laptops. It works, and most of the wiring
already landed in `508eae4`. But three things change materially when this leaves your
LAN, and one of them is a genuine capability regression. Read the tradeoffs before
you commit, because one is not fixable with configuration.

---

## The one that cannot be fixed: your IP gets worse

Camoufox defeats *fingerprinting* — `navigator.webdriver`, canvas, WebGL, a real
Windows Firefox UA from a Linux container. It has never been able to change your IP's
reputation, and that half of anti-bot detection is the half that gets harder on a
platform.

| | laptop | Railway |
|---|---|---|
| IP class | residential | datacenter |
| Anti-bot ranking | ordinary consumer | known cloud range, pre-scored hostile |

Concretely, expect:

- **Google SERP tiers 1–2 will fail more often** than they already do. The 5-tier
  cascade exists for exactly this and will still answer, but it will land on tiers 3–5
  more of the time.
- **screener.in may start rate-limiting.** The NIFTY 500 harvest that ran clean at
  500/500 from a laptop is the most likely thing to regress. It already backs off on
  429 — that path will get exercised now.
- **Cloudflare-fronted sites will challenge more.** Camoufox passes the fingerprint
  check and then loses on IP anyway.

Nothing in the code fixes this. The only real remedy is residential proxies via
`PROXY_POOL`, which costs money. If a specific harvest degrades badly, running that
one job from a laptop is a legitimate answer — deploying does not have to be all or
nothing.

**Not affected:** anything that is your own product or an authenticated internal API.
Those do not bot-screen you.

---

## Required: two env vars, or it refuses to boot

Set these on the Railway service before the first deploy.

```
MCP_AUTH_TOKEN=<64 hex chars>
```

Generate it locally and never commit it:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

**The server now refuses to start on a detected platform deploy if code execution is
on and no token is set.** That is deliberate. `run_custom_playwright_script` runs
arbitrary Python as root; on your LAN behind a private port that was a reasonable
trade, but Railway hands out a public hostname the moment it boots, and the previous
behaviour — log a warning, serve anyway — is not a control. Nobody reads the boot logs
of a service that came up green.

If you would rather not use a token, disable code execution instead:

```
MCP_ALLOW_CODE_EXECUTION=0
```

Scraping and `browser_act` keep working; saved scripts and custom harvests do not.
For this workload that is probably the wrong trade — the token is easier.

Every request then carries:

```
Authorization: Bearer <MCP_AUTH_TOKEN>
```

`/health` stays open so Railway's healthcheck passes.

---

## Required: a volume, or you lose the script library on every push

The script library lives at `/app/datasets/scripts/`. Railway rebuilds the container
filesystem on **every deploy**, so without a volume your saved scripts, datasets and
job history vanish each time you push — and the symptom is an empty `/scripts`, which
reads as a bug rather than a missing mount.

In the Railway dashboard: **service → Variables → + Volume**, mount path:

```
/app/datasets
```

The server checks `/proc/mounts` at boot and logs one of:

```
Datasets directory is on a mounted volume — durable across deploys.
EPHEMERAL STORAGE: ... saved scripts will be LOST on each deploy.
```

Check that line after the first deploy. Seeds live in git at `seed_scripts/` and are
copied in, so those survive regardless — but anything the agent saves does not.

---

## Connecting a claude.ai custom connector

Claude Code and n8n are handed `MCP_AUTH_TOKEN` out of band and just send it. A
claude.ai custom connector cannot: it follows the MCP authorization spec, which
means it fetches `/.well-known/oauth-protected-resource` first to find out where
to authenticate.

Until `mcp_oauth.py` landed, `_BearerAuthMiddleware` guarded every path except
`/health`, so that document returned **401**. The client learned the resource was
protected and had no way to discover how to get in, because the document that
would have told it was itself behind the credential it was trying to obtain. The
flow dead-ended on `https://claude.ai/settings/mcp/auth_error`, which says
nothing about the cause. If that page ever comes back, check this first:

```bash
curl -s -o /dev/null -w '%{http_code}\n' \
  https://<your-app>.up.railway.app/.well-known/oauth-protected-resource
```

`200` is correct. `401` means the middleware is guarding the discovery documents
again and no client will ever complete the flow.

The server is now its own authorization server. There is no third-party IdP
because there is exactly one user, and consent is gated behind `MCP_AUTH_TOKEN`
rather than a new user store: anyone holding that token can already call every
tool directly, so reusing it grants nothing new and leaves nothing extra to
maintain.

To connect: **Settings → Connectors → Add custom connector**, URL

```
https://<your-app>.up.railway.app/mcp
```

Claude registers itself (RFC 7591), sends you to `/authorize`, and that page asks
for one thing: paste `MCP_AUTH_TOKEN`. That is the whole flow. Access tokens last
7 days and refresh silently for 180; both are tunable via `OAUTH_ACCESS_TOKEN_TTL`
and `OAUTH_REFRESH_TOKEN_TTL`.

Set `OAUTH_ISSUER` only if you put a custom domain in front. Otherwise the issuer
is derived from `X-Forwarded-Host`, which is correct behind Railway's proxy.

Token state persists to `oauth_state.json` **on the datasets volume**. Without the
volume mounted, every deploy silently logs the connector out, which looks exactly
like the bug above and is the second thing to check.

## What you lose

- **noVNC browser-watching (`:6080`).** Railway exposes one public port per service.
  Scraping is unaffected — the display was only ever for watching automation, and
  `entrypoint.sh` is already best-effort about it, so a missing display degrades
  browser automation without touching the API.
- **In-flight jobs on deploy.** A push restarts the container and kills running work.
  Jobs persist to `/tmp/mcp_jobs`, which is *not* the volume — so deploy when nothing
  is running, or point `MCP_JOBS_DIR` at the volume too.

## What it costs

Camoufox is Firefox: budget **~1 GB RAM per concurrent browser**, plus the base
server. The image carries both Camoufox and Playwright Chromium, so it is over 1 GB
and cold starts are slow. Railway bills per GB-hour, so an always-on instance is a
real monthly line item rather than a rounding error. Scale the service to zero when
idle if the workload is bursty.

---

## Deploy

1. Push `main`.
2. Railway → New Project → Deploy from GitHub → this repo. `railway.toml` already
   selects the Dockerfile and points the healthcheck at `/health` with a 300s timeout,
   which the browser-layer build needs.
3. Set `MCP_AUTH_TOKEN`. Add the volume at `/app/datasets`.
4. Deploy, then check the logs for these four lines:

```
Scrapling fingerprint pin (Chrome 132): not requested
Browser engines — playwright chromium: yes | camoufox browser: yes (browser 152.0.4-beta.28)
Bearer token auth ENABLED. /health stays open
OAuth 2.1 ENABLED. Discovery at /.well-known/oauth-protected-resource
Datasets directory is on a mounted volume — durable across deploys.
```

**`not requested` is the correct state**, despite how it reads. `e87744f` removed the
hardcoded Chrome 132 pin from both the Dockerfile sed and `server.py` so the stack
follows browserforge's current fingerprint data instead of a frozen version. The pin
survives only as an opt-in escape hatch via `SCRAPLING_FINGERPRINT_VERSION`.

Do not set that variable to "fix" this line. Pinning a version browserforge has no
data for makes `generate_headers()` raise at import and the container dies at boot
with no request ever reaching it, which is the failure the comment at `server.py:112`
describes. This doc said `applied` until 2026-08-14 and cost a debugging cycle.

If `camoufox browser: no`, the browser layer did not build — that is the one failure
worth stopping for, because stealth silently degrades to detectable Chromium rather
than erroring.

5. Verify from anywhere:

```bash
curl -s https://<your-app>.up.railway.app/health
```

```bash
curl -s -H "Authorization: Bearer $MCP_AUTH_TOKEN" https://<your-app>.up.railway.app/scripts
```

6. Seed the library once (it starts empty behind a fresh volume):

```bash
railway run bash -c 'cp /app/seed_scripts/*.py /app/seed_scripts/*.json /app/datasets/scripts/'
```

7. Point n8n at `https://<your-app>.up.railway.app/mcp` with the bearer token, and
   drop the Cloudflare tunnel — `tunnel.py` exists only to expose a laptop and has no
   purpose here.

---

## Changing a variable stops the container without restarting it

When the service was deployed with `railway up` (a local upload rather than a
connected GitHub source), editing any service variable stops the running container
and does **not** start a new one. There is no source to rebuild from, so nothing
takes its place and the service sits at `502 Application failed to respond` with the
logs ending on `Stopping Container` and no boot lines after it.

The fix is one command, not a debugging session:

```bash
railway redeploy --service <service-id> --yes
```

Connecting the GitHub repo as the service source removes this behaviour, because a
variable change then triggers a real redeploy.

## Known build issue, already fixed

`scrapling` pulls in `mcp` v2 while this server is written against the v1 API. Three
commits (`19bf2b2`, `d5631f1`, `7221fcf`) sorted the install order and pinned it. If a
future dependency bump resurrects `ImportError` on `mcp.server.fastmcp`, that conflict
is where to look first.

`camoufox` and `playwright` are still unpinned in `requirements-browser.txt`. That has
already broken the launch once (a Playwright 1.61 / Camoufox Juggler mismatch, papered
over with `no_viewport=True`). A rebuild picks up whatever is current, which on a
platform means an unrelated push can break browsers. Worth pinning both before you
rely on this.
