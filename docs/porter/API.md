# Porter fare estimate API

The live `porter_fare` workflow takes pickup and drop coordinates and returns one fare quotation containing all available vehicle microtypes. Pass `vehicle_type` to select one. It does not geocode text addresses.

- Endpoint: `POST https://scrapa-mcp-production.up.railway.app/scripts/porter_fare/run`
- Scrapa authentication: `Authorization: Bearer <MCP_AUTH_TOKEN>`
- Body: `{"params": {...}}`
- Hosted workflow: [porter_fare.py](../../saved_scripts/porter_fare.py)
- Successful artifact contract: [fare-record.schema.json](fare-record.schema.json)

## Request

```bash
curl -X POST 'https://scrapa-mcp-production.up.railway.app/scripts/porter_fare/run?wait=60' \
  -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{
    "params": {
      "from_lat": 28.6315,
      "from_lng": 77.2167,
      "to_lat": 28.6129,
      "to_lng": 77.2295,
      "vehicle_type": "2 Wheeler"
    }
  }'
```

| Parameter | Required | Meaning |
|---|---|---|
| `from_lat`, `from_lng` | Yes | Pickup coordinates |
| `to_lat`, `to_lng` | Yes | Drop coordinates |
| `vehicle_type` | No | Supported vehicle name or Porter vehicle ID; omit for all quoted microtypes |

Supported names include `2 Wheeler`, `3 Wheeler`, `Tata Ace`, and `Pickup 8ft`. Omit `vehicle_type` from the example request to return every quoted microtype. Latitude must be between -90 and 90, longitude between -180 and 180. The deployment uses Porter geo region `2` by default; `PORTER_GEO_REGION_ID` can configure another region.

## Response

With `?wait=60`, a completed job has the workflow result at `items[0].data`. This is an illustrative result shape; the fare and IDs are placeholders:

```json
{
  "status": "success",
  "http_status": 200,
  "pickup": {"lat": 28.6315, "lng": 77.2167},
  "drop": {"lat": 28.6129, "lng": 77.2295},
  "fares": [
    {"vehicle_id": 97, "vehicle": "2 Wheeler", "fare": 150, "quotation_uuid": "..."}
  ],
  "fare_count": 1,
  "token_id": "a1b2c3d4e5f6",
  "platform": "unknown",
  "source_fetched_at": "2026-09-28T13:03:38+00:00",
  "records_written": 1,
  "artifacts": ["/app/datasets/porter_fare_<run>/fares.json"]
}
```

The response also includes `workflow_complete` and `scope`. If the request returns HTTP `202` with a `job_id`, poll `GET /jobs/<job_id>` with the Scrapa bearer token until `done` is true. Download an artifact through `GET /files/<path relative to /app/datasets>`.

A missing or invalid coordinate fails before a quotation request. Porter HTTP `401`, `403`, and `429` responses end that run and appear as a failed result with `http_status`. The workflow does not automatically try another session after a rejection.

## Session selection and data provenance

The service reads the CSV URL in its `PORTER_TOKEN_SHEET_URL` environment variable. Each `TOKEN` cell must contain JSON with `customer.auth_token`, `customer.mobile`, and `customer.uuid`. The sheet is cached in a private temporary file for 60 seconds. On every run, the workflow randomly selects one valid session, then sends its token and matching mobile number in the Porter headers. A session may be selected on consecutive runs by chance.

The caller does not send a Porter token or mobile number. Raw token values, mobile numbers, and the sheet URL are not committed or returned. `token_id` is a stable 12-character hash of the customer UUID for comparing quotes by session.

An optional `platform` or `Platform` sheet column is copied to the result. The current sheet has no such column, so the result says `unknown`. The current HTTP client headers identify as Android for every selected session; `token_id` records session differences but does not establish native iOS client behavior.

## Verification and repository state

On 2026-09-28 the sheet parsed as 18 unique sessions. The live coordinate-only call returned 17 vehicle fares; a Tata Ace call returned one. Those calls recorded different `token_id` values. The hosted workflow is published and verified, and seven offline tests pass. The repository change is in [PR #2](https://github.com/arvind249045/scrapa/pull/2); the live workflow was published to Scrapa's saved-script volume separately from merging that PR.
