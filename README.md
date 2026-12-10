# Scrapa

Scrapa is a hosted scraping and automation engine. You write a Python job once, publish
it, and from then on call it by name over MCP or plain HTTP. Its outbound traffic leaves
through an Indian mobile IP (a Tailscale exit node), so Indian government and commerce
portals that block foreign or datacentre IPs (GeM, CPPP, state e-procurement, Porter)
work.

- Live: `https://scrapa-mcp-production.up.railway.app`
- Health (open, no auth): `GET /health`
- Agent guide, served live: `GET /readme` (source: `SCRAPA_AGENT_GUIDE.md`)

## The two real projects built on scrapa

Scrapa is the engine. Two finished products run on top of it. Everything else in the repo
is either the engine itself or, in `archive/`, clearly-marked junk you can ignore.

| Project | What it is | Docs |
|---|---|---|
| **Tender Hunter** | Nightly watch of ~59 Indian tender portals with an incremental ledger, GenAI-build shortlisting, LLM eligibility judging, and an emailed summary. Includes the n8n workflow and the minimum setup to run it. | [`docs/tenders/`](docs/tenders/) |
| **Porter** | Porter customer-app login and in-app API (fare, and more) from the Indian mobile IP. | see [Porter fare workflow](docs/porter/README.md) |

`archive/` is internal scratch (old laptop-build notes, one-off dev scripts). Not part of
the product. See `archive/README.md`.

## The engine runs on Railway and builds straight from this repo

Railway deploys the `scrapa-mcp` service from the `main` branch using the `Dockerfile`
(`railway.toml` pins the builder). A push to `main` triggers a rebuild and redeploy, so
**`main` is always what is running**. Keep it deployable.

- Persistent volume mounted at `/app/datasets`. Saved workflows, ledgers and run
  artifacts live here and survive redeploys. The Docker image does not contain them.
- Required env var: `MCP_AUTH_TOKEN` (64 hex chars). The server refuses to boot without
  it. Every authenticated call sends `Authorization: Bearer <MCP_AUTH_TOKEN>`.
- Optional: `OAUTH_ACCESS_TOKEN_TTL`, `OAUTH_REFRESH_TOKEN_TTL` for the OAuth path that
  clients which cannot send a static token use instead.
- Note: editing any Railway variable stops the container; a code push is what triggers a
  clean redeploy. See `RAILWAY_DEPLOY.md`.

## Two ways to call it

Same auth for both: `Authorization: Bearer <MCP_AUTH_TOKEN>`.

**MCP** (for Claude Code, n8n AI nodes, agents):
```
claude mcp add --transport http -s user scrapa \
  https://scrapa-mcp-production.up.railway.app/mcp \
  --header "Authorization: Bearer <token>"
```

**HTTP API** (for n8n HTTP nodes, cron, curl):

| Method | Path | Purpose |
|---|---|---|
| GET  | `/health` | Liveness, no auth |
| GET  | `/readme` | The agent guide |
| GET  | `/scripts` | Catalogue of saved workflows (names, descriptions, run stats) |
| POST | `/scripts/<name>/run` | Run a saved workflow. Body `{"params": {...}}`. Returns 202 + `job_id`. Add `?wait=<seconds>` to hold the connection until the job finishes and get the result back directly (this is how one n8n HTTP node calls a script). A job that outlives the wait still returns 202. |
| GET  | `/jobs/<job_id>` | Job status. `done: true` when finished; result in `items[0].data` |
| GET  | `/files/<path>` | Any file under `/app/datasets` (ledgers, CSVs, exported script code) |
| GET  | `/datasets` | Research datasets |

## Saved workflows are the unit of work

A workflow is a Python script stored on the volume at `/app/datasets/scripts/<name>.py`,
with a sidecar `<name>.json` holding its metadata and reusable contract. You do not edit
those files by hand on the server. You publish:

- `publish_workflow(name, description, script_code, workflow_spec, params)` runs the
  script live, verifies its `mcp_save(...)` result, and only then saves it to the library.
- `run_saved_script(name, params)` (MCP) or `POST /scripts/<name>/run` re-runs it. The
  code never re-enters an agent's context.
- Inside a script: `mcp_params()` reads the caller's params, `mcp_save({...})` returns the
  summary. Long jobs (over ~25 s) move to the background and hand back a `job_id`.

`saved_scripts/` in this repo is a **mirror** of the live library, committed so everything
running is under version control. It is the source of truth for reading, but the running
copy is on the volume. Re-export after publishing (loop in `saved_scripts/README.md`):
```
GET /files/scripts/<name>.py    and    /files/scripts/<name>.json
```

## Repo layout

| Path | What |
|---|---|
| `server.py` | The whole engine: FastMCP server, the scraping and browser tools, the HTTP API, the saved-workflow runner |
| `mcp_oauth.py` | OAuth 2.1 for clients that cannot send a static token |
| `tunnel.py` | Self-tunnel state helper (writes the live public URL) |
| `entrypoint.sh` | Container start: tunnel, then the server |
| `Dockerfile`, `railway.toml`, `docker-compose.yml` | Build and deploy. Dockerfile installs Chromium and Camoufox (layer order is load-bearing) |
| `requirements.txt`, `requirements-browser.txt` | Python deps |
| `scripts/tenders/` | Source copies of the tender workflows (see below) |
| `seed_scripts/` | Workflows seeded into the library on first boot, with their `.json` specs |
| `saved_scripts/` | Full mirror of the live saved-workflow library (all 21), `.py` + `.json` |
| `tests/` | The real test suite (bind-mounted, not baked into the image) |
| `docs/tenders/` | Tender Hunter: the project doc plus its n8n workflow (`tenderhunter.n8n.json`) |
| `*.md` | `SCRAPA_AGENT_GUIDE.md` (the live `/readme`), `PRODUCT_EXPLAINER.md`, `RAILWAY_DEPLOY.md` |

MCP tools exposed by `server.py`: `scrape_to_markdown`, `scrape_stealth`,
`scrape_dynamic`, `screenshot`, `batch_scrape`, `crawl_site`, `extract_structured`,
`start_bulk_scrape_job`, `check_scrape_job`, `start_research_session`,
`finalize_research_session`, `research_session_status`, `run_custom_playwright_script`,
`browser_open`, `browser_observe`, `browser_act`, `browser_read_text`, `browser_console`,
`browser_close`, `execute_browser_script`, `publish_workflow`, `list_scripts`,
`get_script`, `run_saved_script`.

## The tender project: how it runs

The tender feeds are a set of saved workflows that watch Indian tender portals and return
only what is new. They are incremental by design: each keeps a full-state CSV ledger on
the volume, scrapes everything only when no ledger exists yet, then returns only new rows.

**Listeners** (one source each), all under `scripts/tenders/`:

| Script | Source |
|---|---|
| `gem_new_bids_listener` | GeM BidPlus (ongoing bids and reverse auctions) |
| `nic_gep_tenders_listener` | Any NIC GePNIC portal (CPPP and most states/UTs); pass `base_url`, `portal` |
| `cppp_new_tenders_listener` | CPPP eProcure (kept for existing callers; NIC listener supersedes it) |
| `doitc_rajasthan_new_tenders_listener` | DoIT&C / RISL Rajasthan |
| `html_tender_page_listener` | Any organisation's own tender page; pass `url`, `site` |
| `it_dept_tenders_listener` | Central and state IT bodies the generic page listener could not read |

**Router**: `tender_leads_router` makes one call over a list of sites (default: the 58
Software Priority sites, plus GeM, CPPP, DoIT&C and generic NIC and HTML pages), routes
each to the right listener, and returns new leads in one de-duplicated schema.
`mode=snapshot` returns every open tender instead of only new ones.

**Filters** (layered, cheap first): `tender_opportunity_filter` is a keyword layer that
shortlists GenAI build tenders for an LLM to judge downstream. `tender_social_filter`
does the NGO and social-sector tiers. `tender_eligibility_text` and `document_bundle_text`
pull the bid PDF and every document nested inside it (GeM ATC, scope, buyer docs, ZIP
members) as text for the LLM to read. `gem_award_search` looks up what similar closed
bids were awarded at. `tender_leads_peek` is a read-only count of what is new since the
last run, against a throwaway copy of the ledger.

**How to call one** (incremental, since your last call):
```
JOB=$(curl -s -X POST -H "Authorization: Bearer $T" -H "Content-Type: application/json" \
  -d '{"params": {"since": "<as_of from your last call>"}}' \
  $B/scripts/tender_leads_router/run | jq -r .job_id)
curl -s -H "Authorization: Bearer $T" $B/jobs/$JOB   # poll until done:true
```
Pass no `since` on the first call to get the whole ledger; the response carries an `as_of`
you send back next time. Ledgers: `GET /files/govt-tenders/<source>/state/ledger.csv`.

Rules for tender work: keep it incremental (ledger, only new after first run), never bulk
download PDFs (the volume is small, record links instead), and keep parallelism at 6
workers or fewer. Full param and ledger reference: `SCRAPA_AGENT_GUIDE.md`.

## The Porter login flow: how it runs

`porter_api` is a saved workflow that talks to the Porter customer app gateway
(`customerapp-gateway.porter.in`) from the Indian mobile IP. It is what lets an assistant
log in as the account holder and then call authenticated Porter endpoints.

**Actions** (`params.action`): `check_exists`, `send_otp`, `verify_otp`, and a generic
authenticated `call`.

**The session-identity rule (this is the whole trick).** Porter binds an OTP challenge to
a login session identified by four headers: `device_id_v2`, `installation-id`,
`app-session-id`, `login-id`. If `verify_otp` is sent without the same four values that
`send_otp` used, Porter cannot match the code and returns `406 {"error":"OTP expired."}`.
That message is generic: it fires for a wrong or unmatched OTP too, not only a real
timeout. An early version sent only `device_id_v2`, so every valid code looked expired.

**How the script handles it.** On `send_otp` the script mints the four IDs at random (a
16-hex device id and three v4 UUIDs), sends the SMS, and returns the four IDs in its
result. The caller reuses that same set on `verify_otp`. A correct code then validates and
Porter returns `{"customer": {"auth_token": ...}}`. No emulator or VM is needed at login
runtime, plain HTTP with synthetic IDs mints a token, as long as Porter adds no
attestation later.

**Call it:**
```
# 1. send: mints and returns device_id, installation_id, app_session_id, login_id
curl -s -X POST -H "Authorization: Bearer $T" -H "Content-Type: application/json" \
  -d '{"params": {"action": "send_otp", "mobile": "9653810720"}}' \
  "$B/scripts/porter_api/run?wait=60"

# 2. verify: pass the OTP plus the SAME four ids from step 1
curl -s -X POST -H "Authorization: Bearer $T" -H "Content-Type: application/json" \
  -d '{"params": {"action": "verify_otp", "mobile": "9653810720", "otp": "123456",
       "device_id": "...", "installation_id": "...", "app_session_id": "...",
       "login_id": "..."}}' \
  "$B/scripts/porter_api/run?wait=60"
```

**n8n wiring.** The workflow "Porter OTP via Scrapa" calls `POST /scripts/porter_api/run`
from an HTTP node. Send OTP returns the four IDs under `body.items[0].data`; Verify OTP
references those plus the OTP. Keep the two legs on one session: never regenerate the IDs
between send and verify. Related: `porter_fare` (coordinate and vehicle fare estimate; see
[Porter fare workflow](docs/porter/README.md)).

## Local development

```
docker compose up --build      # runs the full image locally
# or, server only against a local Python env:
pip install -r requirements.txt -r requirements-browser.txt
MCP_AUTH_TOKEN=<dev token> python server.py
```
`tests/` holds the suite (`live_smoke.py`, `test_server_logic.py`, browser and auth
tests). The Dockerfile also does an import smoke test at build time, so a broken
`server.py` fails the build before it can deploy.

## Contributing

- Branch per change (`feat/`, `fix/`, `chore/`), open a PR, keep `main` green. `main`
  auto-deploys, so never push half-finished work to it.
- Adding or changing a workflow: develop with `run_custom_playwright_script`, then
  `publish_workflow` (which verifies it live), then re-export into `saved_scripts/` and
  commit so git matches the volume. Two sessions may edit the same script, so always copy
  from the live file (`GET /files/scripts/<name>.py`) before publishing over it.
- Do not commit secrets. `MCP_AUTH_TOKEN` lives only in Railway env. `*.json` is
  gitignored except the tracked `seed_scripts/*.json` and `saved_scripts/*.json` specs.
- Keep the operating rules: Indian egress only, 6 workers max, no bulk file downloads.
