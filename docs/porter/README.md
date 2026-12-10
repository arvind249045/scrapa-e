# Porter fare workflow

For the request, response, and session-selection details, see the [API reference](API.md).

`porter_fare` takes pickup and drop coordinates and returns Porter fare estimates. The four coordinate fields are required. `vehicle_type` is optional: omit it to return every quoted vehicle microtype, or pass a supported name or Porter vehicle ID to select one.

The deployment sets `PORTER_TOKEN_SHEET_URL` to a CSV export URL for the team session sheet. The workflow caches the sheet for 60 seconds in a private temporary file; each run reads its `TOKEN` column, parses the nested `customer.auth_token`, `customer.mobile`, and `customer.uuid`, then randomly selects one session for the quotation headers. Tokens and mobile numbers do not appear in results or Git. A stable hash of the customer UUID appears as `token_id` so you can compare fares by session. If the sheet later has a `platform` column, that label is recorded too; the present sheet has no platform field, so current records say `unknown`.

Call `POST /scripts/porter_fare/run` with Scrapa's own bearer auth:

```json
{"params":{"from_lat":28.6315,"from_lng":77.2167,"to_lat":28.6129,"to_lng":77.2295}}
```

Add `"vehicle_type":"2 Wheeler"` to return one vehicle. Supported names include `2 Wheeler`, `3 Wheeler`, `Tata Ace`, and `Pickup 8ft`; numeric IDs already in the workflow also work. The successful artifact follows [the fare record schema](fare-record.schema.json).

Each run makes one quotation request. Missing or invalid coordinates fail before sending a request. A 401, 403, or 429 response is reported and ends that run; it does not trigger an automatic request with another session.

The hosted workflow was published and verified on 2026-09-28. A live coordinate-only call returned 17 vehicle fares; a call selecting Tata Ace returned one fare. Both returned non-secret session IDs, and the two calls sampled different sessions.
