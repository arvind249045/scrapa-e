# Tender Hunter

A worked example of an agent built on scrapa: ~60 Indian tender websites scraped on a
nightly schedule.

Every night it watches ~59 Indian government tender portals, keeps an incremental ledger of
every tender it has ever seen, and returns only what is new. An optional keyword/relevance
filter can shortlist the tenders that match your own criteria, read each shortlisted
tender's eligibility text, and have an LLM judge the fit, before it writes a Google Sheet
and emails a summary. Nothing is scraped twice and nothing is missed after a failed night.

It has two halves:
1. **The scrapa scripts** (the engine): the listeners, the router, the filter, the
   eligibility reader, the award lookup. They live on scrapa and run from the Indian mobile
   IP so the portals do not block them.
2. **The n8n workflow** (`tenderhunter.n8n.json` in this folder): the nightly orchestration
   that calls those scripts, keeps per-site cursors, and drives the LLM and the delivery.

## The ledger logic (the core idea)

Every listener keeps a **full-state CSV ledger** on the scrapa volume at
`/files/govt-tenders/<source>/state/ledger.csv`. The rule is always the same:

- **No ledger yet** (first ever run for a source): scrape the whole listing and write the
  ledger. Everything is "first seen" now.
- **Ledger exists**: read the source, compare against the ledger, append only rows never
  seen, and return only those new rows. Each row carries `first_seen`, `last_seen`, status.
- Every call returns an **`as_of`** timestamp. You pass it back as `since` on the next call
  to get only what appeared after it. That is what makes the feed incremental and exact.

In the n8n workflow the `as_of` per site is stored as a **cursor** in workflow static data
(`$getWorkflowStaticData`), keyed by the site URL. Each site resumes from the `as_of` of its
own last successful run, so one site failing does not skip or double another. n8n persists
static data for **active (production) runs only**, not manual test executions.

## The scrapa scripts it uses

| Script | Role | Called by |
|---|---|---|
| `tender_leads_router` | One call over a list of sites; routes each site to the right listener and returns new leads in one de-duplicated schema | n8n "Listener (per site)" |
| `gem_new_bids_listener` | GeM BidPlus | the router |
| `nic_gep_tenders_listener` | Any NIC GePNIC portal (CPPP and most states/UTs); `base_url`, `portal` | the router |
| `cppp_new_tenders_listener` | CPPP eProcure (kept for existing callers) | the router |
| `doitc_rajasthan_new_tenders_listener` | DoIT&C / RISL Rajasthan | the router |
| `html_tender_page_listener` | Any organisation's own tender page; `url`, `site` | the router |
| `it_dept_tenders_listener` | Central and state IT bodies the generic page listener could not read | the router |
| `tender_opportunity_filter` | Keyword layer that shortlists tenders matching your own keyword tiers (recall mode keeps borderline ones for the LLM) | n8n "Keyword filter" |
| `tender_eligibility_text` | For each shortlisted row, the tender document plus every file nested inside it, as text for the LLM | n8n "Fetch eligibility" |
| `document_bundle_text` | Reads a tender document and everything nested in it (PDF links, DOCX links, ZIP members) | used by the eligibility script |
| `gem_award_search` | Looks up what similar closed GeM bids were awarded at | the LLM agent, as a tool |

Source copies are in `scripts/tenders/`; the exact live versions (all params, ledger
formats) are mirrored in `saved_scripts/`. Full param reference: `SCRAPA_AGENT_GUIDE.md` or
`GET /readme`.

## The n8n workflow, step by step

Import `docs/tenders/tenderhunter.n8n.json`. It is 22 nodes. Flow:

1. **Daily 23:00 IST** (schedule trigger) fires the run.
2. **Create spreadsheet** makes that day's Google Sheet for output.
3. **Load cursors** reads the per-site `as_of` cursors from workflow static data. Sites with
   no cursor yet fall back to `default_since` (seed date in the node, set it to "now" when
   you start fresh, see setup).
4. **Sites (59)** is a Set node holding the list of portals as JSON
   (`name, url, state, level`). **Split Out** + **Loop Over Items** iterate them one by one.
5. **Listener (per site)** POSTs to
   `…/scripts/tender_leads_router/run?wait=840` with
   `{ params: { sites: [<this site>], since: <cursor for this url or default_since>,
   inline_limit: 100000, site_workers: 1 } }`. Node timeout 900 s.
6. When the loop finishes, **Aggregate** + **Clean for ledger** normalise the rows and
   compute a `lead_key`. **Append to Ledger** writes them to the Google Sheet.
7. **Build filter batch** + **Keyword filter** POST to
   `…/scripts/tender_opportunity_filter/run?wait=600` with
   `{ params: { rows, recall: true, compact: true, inline_limit: 5000, out_name: 'n8n_daily' } }`.
8. **Any candidates?** gates the rest. If there are shortlisted rows, **Build eligibility
   batch** joins each candidate back to its full ledger row (engine, portal URL, document
   link), caps at 60, and **Fetch eligibility** POSTs to
   `…/scripts/tender_eligibility_text/run?wait=600` with
   `{ params: { rows, max_rows: 60, max_chars: 6000, workers: 6 } }`.
9. **Build agent input** shapes `{ today, tenders: [...] }`. The **AI Agent** (a bid desk
   analyst system prompt that you point at whatever work you are bidding on, on **OpenAI
   Chat Model**) judges fit. Its tools: **Search past GeM awards** (`gem_award_search`) and
   **Send summary email** (Gmail).
10. **Keep shortlisted** + **Append shortlisted** write the LLM-approved tenders to the
    shortlist tab of the sheet.

## Minimum setup to run it in your n8n

1. **Import** `docs/tenders/tenderhunter.n8n.json` (Workflows → Import from File).
2. **Create these four credentials.** The nodes reference them by name, so either name yours
   the same or re-point each node after import:
   | Credential type | Name in the workflow | What it is |
   |---|---|---|
   | Header Auth / Bearer (`httpBearerAuth`) | `scrapa` | The scrapa `MCP_AUTH_TOKEN`, sent as `Authorization: Bearer <token>` |
   | Google Sheets OAuth2 (`googleSheetsOAuth2Api`) | `Google Sheets account 73` | The Google account that owns the output sheet |
   | OpenAI (`openAiApi`) | `OpenAi account 103` | OpenAI API key for the analyst LLM |
   | Gmail OAuth2 (`gmailOAuth2`) | `Gmail account 88` | The account that emails the summary |
3. **Point the Google Sheets nodes** (Create spreadsheet, Append to Ledger, Append
   shortlisted) at your own spreadsheet/tabs.
4. **Set the recipient** in "Send summary email".
5. **Confirm the scrapa scripts exist.** If you use the shared scrapa instance they are
   already published (`GET /scripts`). If you run your own scrapa, publish them from
   `saved_scripts/` with `publish_workflow` first.
6. **Seed the cursor.** On the very first run cursors are empty, so every site uses
   `default_since` in the "Load cursors" node. Set `default_since` to the current time if you
   want only tenders from today onward; leave the seed date to backfill from then.
7. **Activate** the workflow. It runs nightly at 23:00 IST.

## Operating rules and gotchas

- **Incremental only.** Ledgers live on the scrapa volume; never re-scrape from scratch once
  a ledger exists. Never bulk-download PDFs (the volume is small), record the links.
- **Keep parallelism at 6 workers or fewer** across scrapa calls.
- **`wait=` must match job length.** The router uses `wait=840`, the filter and eligibility
  use `wait=600`, and the n8n HTTP node timeouts are set above those (900 s / 660 s). A cold
  scrapa container plus 59 sites is slow, do not lower these.
- **Cursors persist for active runs only.** A manual test run does not save static data, so
  the next manual run will re-pull from `default_since`. Test with that in mind.
- **The bearer token is a shared secret.** It is only in the `scrapa` credential, never in
  the workflow JSON. Rotate it in Railway if it leaks.

## Extending it

- **Add a portal:** add an entry to the "Sites (59)" node. A NIC GePNIC portal routes
  automatically through `nic_gep_tenders_listener`; a bespoke page uses
  `html_tender_page_listener`; a portal the generic reader cannot parse needs its own
  listener published to scrapa and a route added in `tender_leads_router`.
- **Change what counts as a lead:** edit `tender_opportunity_filter` (keyword tiers) and the
  AI Agent system prompt (final judgement).
