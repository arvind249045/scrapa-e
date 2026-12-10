# Tender workflows

Source copies of the saved scrapa workflows behind the tender feeds. They run from the
script library on the Railway volume (`/app/datasets/scripts/`), not from this folder:
a change here goes live only when it is published with `publish_workflow`, which runs it
and verifies the result first. Keep this folder in step with what is published, and always copy from the live library (`GET /files/scripts/<name>.py`), never publish from this folder without checking the live file first: two sessions edit these scripts.

| Script | Role |
|---|---|
| `tender_leads_router.py` | One call over a list of sites; routes each to a listener and returns new leads |
| `nic_gep_tenders_listener.py` | Any NIC GePNIC portal (CPPP and most states and UTs) |
| `html_tender_page_listener.py` | Any organisation's own tender page |
| `gem_new_bids_listener.py` | GeM BidPlus |
| `doitc_rajasthan_new_tenders_listener.py` | DoIT&C / RISL Rajasthan |
| `cppp_new_tenders_listener.py` | CPPP (superseded by the NIC listener, kept for existing callers) |
| `tender_opportunity_filter.py` | Keyword layer that shortlists GenAI build tenders (optionally AI/ML) for an LLM to judge |

Usage, params and ledger formats: `SCRAPA_AGENT_GUIDE.md`, or `GET /readme`.
