# Scrapa agent guide

Scrapa is a hosted scraping engine (Scrapling, Camoufox and Playwright) running on Railway. You can drive it as an MCP server with 24 tools, or call it as a plain HTTP API with no LLM at all. This guide is what an agent needs to use it fully.

- **Base URL:** `https://scrapa-mcp-production.up.railway.app`
- **MCP endpoint:** `/mcp` (streamable HTTP). SSE is also served at `/sse`, but it is deprecated.
- **This guide:** `GET /readme`

## Access

Every route except `/health` needs `Authorization: Bearer <MCP_AUTH_TOKEN>`. Ask the scrapa owner for the token.

- **Claude Code:** `claude mcp add --transport http -s user scrapa https://scrapa-mcp-production.up.railway.app/mcp --header "Authorization: Bearer <token>"`
- **claude.ai custom connector:** add `https://scrapa-mcp-production.up.railway.app/mcp`. It logs in over OAuth 2.1, and the consent page asks for the token once.
- **n8n and cron jobs:** send the same header on every HTTP request.

## Network

Outbound traffic leaves through a Tailscale exit node on an Indian mobile connection. So sites that block foreign datacenter IPs, such as GeM, work.

- Requests take a little longer than from a datacenter, and they depend on that device being online.
- Every fetcher, browser and custom script is routed this way automatically.
- `GET /health` is open and shows whether the server is up.

## Pick the cheapest tool that works

1. **`list_scripts()` first.** A verified saved workflow may already do the job. `run_saved_script(name, params)` runs it without the code entering your context.
2. **One page:** `scrape_to_markdown(url)`, about a second, no browser. Use `scrape_dynamic` for JavaScript-rendered pages, and `scrape_stealth` when a page is blocked.
3. **More than about 15 pages, or anything API-backed:** use `run_custom_playwright_script`. It runs real Python in the container and returns a small summary.
   - First fetch the raw HTML and search it for a value you can see on the page.
   - If the value is in the HTML, parse the HTML.
   - If it isn't, the data comes from an XHR call. Find that JSON call and replay it, and don't write DOM selectors.
   - Scripts read their inputs with `mcp_params({...})` and return their result with `mcp_save(obj)`.
4. **Captchas, logins and interactive flows:** use `browser_open`, `browser_observe` and `browser_act`. The browser is visible over noVNC, so a person can take over to solve a captcha.
5. **Long jobs:** any tool that runs past 25 seconds moves to the background and returns a `job_id`. Poll it with `check_scrape_job(job_id)`, or `GET /jobs/<job_id>` over HTTP.

## Make a harvest reusable

`publish_workflow(name, description, script_code, workflow_spec, params)` runs the script live, verifies the result, and saves it to the library. The last `mcp_save` must contain:

- `status: "success"`
- `workflow_complete: true`
- `source_fetched_at`
- `records_written`
- `artifacts`: paths under `/app/datasets`
- `scope: {discovered, processed, failed}`

`workflow_spec` needs:

- non-empty strings for `source`, `scope`, `discovery`, `pagination` and `checkpointing`
- an `outputs` list
- `success_criteria: {min_records, max_failures}`

**Tender and lead harvesters must be incremental.** They keep a persistent ledger. They crawl everything only when no state exists, and after that they fetch and return only what is new. Never publish one that re-scrapes the whole source on every run.

## HTTP API (no LLM)

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | Liveness check (no auth) |
| GET | `/readme` | This guide |
| GET | `/scripts` | Catalogue of saved workflows |
| POST | `/scripts/<name>/run` | Run a saved workflow. Body: `{"params": {...}}`. Returns 202 with `job_id`. Add `?wait=<seconds>` to hold the request until the job finishes and get the `/jobs/<id>` payload back directly, which lets n8n call a script from one HTTP node; a job that outlives the wait still returns 202. A malformed body gets a 400; it is never silently ignored. |
| GET | `/jobs/<job_id>` | Job status. `done: true` when finished. The result is in `items[0].data`. |
| GET | `/files/<path>` | Any file under `/app/datasets`, such as a ledger or CSV |
| GET | `/datasets` | Research datasets |

A run from start to finish:

```bash
T=<MCP_AUTH_TOKEN>; B=https://scrapa-mcp-production.up.railway.app
JOB=$(curl -s -X POST -H "Authorization: Bearer $T" -H "Content-Type: application/json" \
  -d '{"params": {}}' $B/scripts/gem_new_bids_listener/run | jq -r .job_id)
until curl -s -H "Authorization: Bearer $T" $B/jobs/$JOB | jq -e .done >/dev/null; do sleep 10; done
curl -s -H "Authorization: Bearer $T" $B/jobs/$JOB | jq '.items[0].data | {new_count, as_of}'
```

## Indian government tender listeners

Saved workflows turn tender portals into live feeds. Each one keeps a **full-state ledger**: every tender it has ever seen, with all its fields, plus `first_seen`, `last_seen` and `status`. On every run it returns **only what is new**.

**Start with `tender_leads_router`.** One call covers every site in a list, and returns new leads from all of them in one de-duplicated schema. The default list is the 58 sites of the Software Priority sheet: GeM, CPPP, the state and UT portals, and IT department and corporation pages. The router sends each site to one of the listeners below. See [The router](#the-router).

| Workflow | Source | A normal run | Full reconcile |
|---|---|---|---|
| `gem_new_bids_listener` | GeM BidPlus, all ongoing bids and reverse auctions | Reads the listing newest-first and stops after 3 pages with nothing new. Takes seconds. | A full crawl every 168 h, so weekly (about 4,300 pages), refreshes every row and marks vanished bids `withdrawn`. `end_date` closes bids on every run, so nothing waits for the sweep. |
| `cppp_new_tenders_listener` | CPPP eProcure, the central government portal. Superseded by `nic_gep_tenders_listener`, which the router uses for CPPP and which shares the same ledger. | Re-fetches only organisations whose tender count changed | A full sweep of every organisation every 6 h, unless you pass `full_sweep_hours` |
| `doitc_rajasthan_new_tenders_listener` | DoIT&C / RISL Rajasthan | One listing request. Opens only new tenders, and open ones with a new corrigendum or deadline. | Every run re-reads the whole listing |
| `nic_gep_tenders_listener` | Any NIC GePNIC portal (most state and UT e-procurement sites). Pass `base_url`, the portal's `.../nicgep/app` address, and `portal`, a display name. | Fetches the organisations whose tender count changed, plus a rotating slice of the least recently verified ones (`sweep_fraction`, default 0.15) | None on a schedule. The rotation reconciles every organisation within a few runs, so no run after the first reads the whole portal. `full_sweep: true` forces one. |
| `html_tender_page_listener` | Any organisation's own tender page. Pass `url` and `site`. | One page request. Falls back to headless Chromium when the plain HTML shows fewer than `min_items` entries. | Every run re-reads the page |

**The first run with no ledger harvests the entire source.** That's minutes for one portal, about 20 minutes for GeM over the exit node, and about an hour for the router's first run across all 58 sites.

### Params

All params are optional:

| Param | Meaning |
|---|---|
| `since` | An ISO timestamp. Returns every tender first seen after it (for Rajasthan, also ones changed after it) instead of only this run's new ones. Save each response's `as_of` and pass it back as `since` next time. Several consumers can then share one ledger without taking each other's rows, and a missed run loses nothing. |
| `inline_limit` | How many rows come back inline in `new_rows`. Default 200. `returned_count` gives the full number, and the `download` CSV always holds them all. |
| `full_sweep` | `true` forces a full reconcile now |
| `full_sweep_hours` | GeM only: the reconcile interval, default 168 h |
| `sweep_fraction` | NIC portals: the share of organisations reconciled per run, default 0.15. `sweep_orgs` sets a fixed number instead. |
| `retention_days` | How long closed tenders stay in the ledger. Default 60 for GeM and CPPP, 365 for Rajasthan. |

### Result

The result sits in `items[0].data` of the job, or directly in the `run_saved_script` result:

- `new_rows`: the rows themselves
- `new_count`: new in this run
- `returned_count`: rows returned. This differs from `new_count` when you pass `since`.
- `as_of`: the timestamp to store for next time
- `mode`: `first_run_full_crawl`, `full_sweep` or `incremental`
- `ledger_rows` and `ledger_open_rows`
- `ledger_url`
- `status`: `success` or `incomplete`. An incomplete run loses nothing: its tenders are picked up next run.

### Ledgers: the full state, one GET each

| Ledger | Columns |
|---|---|
| `/files/govt-tenders/gem/state/ledger.csv` | source, bid_number, bid_id, type, parent_bid_number, items, quantity, ministry, department, start_date, end_date, high_value, rate_contract, global_tendering, url, first_seen, last_seen, status (open, closed or withdrawn) |
| `/files/govt-tenders/cppp/state/ledger.csv` | source, tender_id, ref_no, title, organisation, organisation_chain, published, closing, opening, first_seen, last_seen, status (open or closed) |
| `/files/govt-tenders/doitc-rajasthan/state/ledger.csv` | key, nit, title, last_date, extra, is_open, details (JSON), documents (JSON list of url, label, kind), sig, first_seen, last_seen, status (open, closed, unknown or removed), last_change, last_changed_at |
| `/files/govt-tenders/nic/<host>/state/ledger.csv`, where host looks like `mahatenders_gov_in` | The same columns as CPPP. `source` is the portal name. |
| `/files/govt-tenders/pages/<slug>/state/ledger.csv` | key, site, title, url, context, dates, first_seen, last_seen, status (listed or removed) |

Each ledger also has a `state/meta.json`, with its version, last full sweep, row counts, and the per-organisation counts for NIC portals.

### The router

`tender_leads_router` params, all optional:

| Param | Meaning |
|---|---|
| `mode` | `listen` (default) returns new leads. `snapshot` writes every open tender in every ledger to `/files/govt-tenders/router/all_tenders_snapshot.csv.gz`, one de-duplicated gzipped CSV, to seed a sheet or database. |
| `since` | Passed to every listener. Same meaning as above. |
| `sites` | A list of `{name, url, state, level}` that replaces the 58 defaults |
| `only` | A list of site names or URLs, to run a subset |
| `include_closed` | Snapshot only: include closed and removed rows too |
| `refresh_map` | Re-classify every site. Routing is cached in `/files/govt-tenders/router/site_map.json`; a site that could not be reached is probed again on the next run. |
| `site_workers` | Sites run in parallel. Default 3. |
| `inline_limit` | Leads returned inline in `new_rows`. Default 500. `download` always holds them all. |

### The opportunity filter

`tender_opportunity_filter` is layer one of a two-layer shortlist: keyword tiers over tender titles, with an LLM making the final call downstream. It ships with example tiers you replace with your own vocabulary: `genai` (generative AI, LLM, RAG, chatbots, voice bots and assistants) and `ai_ml` (classic AI and ML); the default is `genai` only. Brand names and licence or hardware purchases are excluded on purpose, so licence and resale tenders stay out of the shortlist.

| Param | Meaning |
|---|---|
| `rows` | Tender rows to score, posted in the request, such as the router's `new_rows`. Without it the filter reads the ledgers on disk, or `csv_path`. |
| `recall` | `true` keeps every tier hit with a score of 0 or more and uses the score only for ranking; rows pushed below 0 by negatives are dropped and counted in `dropped_negative`. Use it when an LLM decides next. |
| `compact` | `true` returns only `tier, score, lead_key, tender_id, title, source, closing, link` inline. |
| `tiers`, `min_score` | Which tiers to return (default `["genai"]`; `ai_ml` is also available), and the threshold when `recall` is off. |
| `since` | Score only tenders first seen after this timestamp. |
| `out_name` | Output CSV name under `/files/govt-tenders/opportunities/`, so separate callers never overwrite each other. |
| `add_keywords`, `add_negatives` | Extend the vocabulary per call. |

Every returned row carries `matched` and `evidence`, the terms that fired and the text around the first hit.

The result has these fields:
- `new_rows`: the leads
- `lead_count`
- `as_of`
- `duplicates_merged`
- `sites_failed`
- `per_site`: per site, the engine, mode, new_count, ledger_url and `needs_custom_scraper`, which is true when a page yielded no tender entries
- `download`: `/files/govt-tenders/router/new_leads_latest.csv`

Lead columns: lead_key, site, state, level, engine, tender_id, ref_no, title, organisation, organisation_chain, published, closing, opening, status, change, link, site_url, first_seen, last_seen, also_on.
- **`lead_key` is stable.** Use it as the unique key when appending to a sheet. It is the tender ID plus a hash of the title, the link for page entries, or title plus closing date otherwise.
- `also_on` lists other sites that carry the same tender.
- **NIC tender pages are session-bound.** So `link` for NIC rows is the portal address; search the `tender_id` there.

### n8n recipe

1. Seed once: run the router with `{"params": {"mode": "snapshot"}}`, then import `all_tenders_snapshot.csv.gz` into the sheet.
2. Run **Schedule** every 30 to 60 minutes.
3. **HTTP POST** `/scripts/tender_leads_router/run` with body `{"params": {"since": "{{ $json.last_as_of }}", "inline_limit": 5000}}`. Any single listener works the same way.
4. **Wait** 60 seconds.
5. **HTTP GET** `/jobs/{{ $json.job_id ?? $json.id }}`.
6. **IF** `{{ $json.done }}` is true. When it is false, loop back to Wait.
7. Split out `items[0].data.new_rows`, and append the rows to your sheet or CRM, matching on `lead_key`.
8. Store `items[0].data.as_of` as the next `since`.

## Rules

- **The data volume is only 0.45 GB.** Never bulk-download files (PDFs, images, archives). Record their links, and read documents downstream.
- **Keep outputs lean.** Keep one latest file, not dated copies.
- **Be gentle.** Six parallel workers is the ceiling, and all traffic shares one mobile connection.
- **The tool descriptions are the reference.** When unsure, read the tool's own description, then `list_scripts()`.
