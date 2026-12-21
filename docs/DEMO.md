# Demo walkthrough

Start the services as described in the [README](../README.md). Optionally start the mock with persistence:
`cd mock-provider && MOCK_STATE_FILE=/tmp/mock-state.json ../.venv/bin/python -m uvicorn app.main:app --port 8001`.

```bash
B=http://127.0.0.1:8000        # backend
M=http://127.0.0.1:8001        # mock provider
P="Authorization: Bearer travel-demo-token"
curl -s -X POST $M/control/reset      # known starting state
```

Sample data: June 2030, destinations Lisbon/Paris/Tokyo/London, transport origins London/Berlin/New York/Lisbon.
`offer-hotel-001` costs 210.00 per traveler, so 420.00 for 2 travelers. The main flow can also be clicked through in `frontend/index.html`.
Responses are JSON; `<...>` marks values to copy from earlier responses.

## 1. Main flow

```bash
# Create a trip (olivia becomes organizer). Note its id and version (1).
curl -s -X POST $B/trips -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"title":"Lisbon","destinations":["Lisbon"],"start_date":"2030-06-10","end_date":"2030-06-13","budget_usd":"2000.00"}'
T=<trip id>

# RBAC: add an editor and a viewer; a stranger is rejected
curl -s -X POST $B/trips/$T/members -H "X-User-Id: olivia" -H "Content-Type: application/json" -d '{"user_id":"eddie","role":"editor"}'
curl -s -X POST $B/trips/$T/members -H "X-User-Id: olivia" -H "Content-Type: application/json" -d '{"user_id":"vera","role":"viewer"}'
curl -s -o /dev/null -w "%{http_code}\n" $B/trips/$T -H "X-User-Id: sam"                       # 403 not a member
curl -s -o /dev/null -w "%{http_code}\n" -X POST $B/trips/$T/documents -H "X-User-Id: vera"    # 403 viewer cannot create documents

# Search each category (transport requires origin)
curl -s -X POST $B/trips/$T/offers/search -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"category":"accommodation","destination":"Lisbon","startsOn":"2030-06-10","endsOn":"2030-06-13","travelers":2}'
curl -s -X POST $B/trips/$T/offers/search -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"category":"transport","origin":"London","destination":"Lisbon","startsOn":"2030-06-10","endsOn":"2030-06-13","travelers":2}'
curl -s -X POST $B/trips/$T/offers/search -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"category":"activity","destination":"Lisbon","startsOn":"2030-06-10","endsOn":"2030-06-13","travelers":2}'
```

Responses carry `search_status` (`complete`/`partial`/`empty`/`failed`), `searched_at`, and per-offer `valid_until`,
`offer_revision` and `price_usd` (a total for the party and the stay; never multiplied by the app).

```bash
# Add the hotel to the itinerary (expected_version = current trip version)
curl -s -X POST $B/trips/$T/itinerary -H "X-User-Id: olivia" -H "Content-Type: application/json" -d '{
 "expected_version":1,"offer_id":"offer-hotel-001","category":"accommodation","title":"Central hotel",
 "start_at":"2030-06-10T15:00:00+01:00","end_at":"2030-06-13T11:00:00+01:00","price_usd":"420.00",
 "offer_revision":"<offer_revision from search>","valid_until":"<valid_until from search>","supplier_id":"supplier-a"}'
# Trip detail shows warnings (overlap/expired_quote) and budget_summary (estimated vs confirmed, remaining)
curl -s $B/trips/$T -H "X-User-Id: olivia"

# Book with explicit confirmation (confirmed_terms must be true)
curl -s -X POST $B/trips/$T/bookings -H "X-User-Id: olivia" -H "Content-Type: application/json" -d '{
 "itinerary_item_id":"<item id>","confirmed_terms":true,"expected_price_usd":"420.00",
 "expected_revision":"<offer_revision>","idempotency_key":"demo-1"}'     # 201 confirmed; budget now counts it as confirmed
# Repeating the same call returns 200 with the same booking (idempotent replay)

# Document: 202 waiting, poll until complete, then download
curl -s -X POST $B/trips/$T/documents -H "X-User-Id: olivia"
curl -s $B/trips/$T/documents/<doc id> -H "X-User-Id: vera"              # viewers may read
curl -s $B/trips/$T/documents/<doc id>/download -H "X-User-Id: vera"

# Assistant (read-only). Deterministic without LLM_API_KEY; mode "llm" with a key.
curl -s -X POST $B/trips/$T/assistant -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"question":"Which hotel fits my budget?","category":"accommodation"}'
curl -s -X POST $B/trips/$T/assistant -H "X-User-Id: olivia" -H "Content-Type: application/json" \
  -d '{"question":"Please book the hotel"}'       # refusal, tools_called is empty
```

## 2. Failure scenarios (mock `/control` endpoints)

**Partial search / failure / timeout.** Fault modes: `ok`, `unavailable`, `timeout`, `rate_limited` for `supplier-a|b|c`.
```bash
curl -s -X PUT $M/control/suppliers/supplier-a/fault -H "Content-Type: application/json" -d '{"mode":"unavailable"}'
# accommodation search: supplier-c still answers -> search_status "partial" with a warning
curl -s -X PUT $M/control/suppliers/supplier-c/fault -H "Content-Type: application/json" -d '{"mode":"timeout"}'
# every accommodation supplier fails -> search_status "failed"
curl -s -X PUT $M/control/suppliers/supplier-a/fault -H "Content-Type: application/json" -d '{"mode":"ok"}'
curl -s -X PUT $M/control/suppliers/supplier-c/fault -H "Content-Type: application/json" -d '{"mode":"ok"}'
```
`timeout` is simulated as a `PROVIDER_TIMEOUT` warning, not an actual delay.

**Changed or unavailable offer (`409 OFFER_CHANGED` / `OFFER_UNAVAILABLE`).** With an itinerary item in place, before booking:
```bash
curl -s -X PUT $M/control/offers/offer-hotel-001 -H "Content-Type: application/json" -d '{"pricePerTraveler":"250.00"}'
# POST /trips/$T/bookings -> 409 {"code":"OFFER_CHANGED", "latest_offer":{...}}
curl -s -X PUT $M/control/offers/offer-hotel-001 -H "Content-Type: application/json" -d '{"available":false}'
# POST /trips/$T/bookings -> 409 OFFER_UNAVAILABLE
curl -s -X PUT $M/control/offers/offer-hotel-001 -H "Content-Type: application/json" -d '{"expire":true}'
# quote expired -> OFFER_CHANGED, and trip detail shows an expired_quote warning once valid_until passes
```
Reset with `POST $M/control/reset` between scenarios.

**Concurrent edit (`409 VERSION_CONFLICT`).** Two users edit with the same version (read `version` from `GET /trips/$T`, here N):
```bash
curl -s -X PATCH $B/trips/$T -H "X-User-Id: olivia" -H "Content-Type: application/json" -d '{"expected_version":N,"title":"A"}'   # 200, version N+1
curl -s -X PATCH $B/trips/$T -H "X-User-Id: eddie" -H "Content-Type: application/json" -d '{"expected_version":N,"title":"B"}'   # 409, current_version N+1
```
Adding or deleting itinerary items with a stale `expected_version` is rejected the same way.

**Provider idempotency/reference conflicts (call the mock directly).**
```bash
curl -s $M/v1/offers/offer-hotel-001 -H "$P"      # copy revision; price is 420.00 for 2 travelers
BODY='{"clientReference":"demo-ref","offerId":"offer-hotel-001","expectedOfferRevision":"<revision>","expectedPrice":{"amount":"420.00","currency":"USD"}}'
curl -s -w "%{http_code}\n" -X POST $M/v1/bookings -H "$P" -H "Idempotency-Key: k1" -H "Content-Type: application/json" -d "$BODY"   # 201
curl -s -w "%{http_code}\n" -X POST $M/v1/bookings -H "$P" -H "Idempotency-Key: k1" -H "Content-Type: application/json" -d "$BODY"   # 200 replay
curl -s -w "%{http_code}\n" -X POST $M/v1/bookings -H "$P" -H "Idempotency-Key: k1" -H "Content-Type: application/json" \
  -d "${BODY/demo-ref/other-ref}"                                                                                                  # 409 IDEMPOTENCY_CONFLICT
curl -s -w "%{http_code}\n" -X POST $M/v1/bookings -H "$P" -H "Idempotency-Key: k2" -H "Content-Type: application/json" -d "$BODY"   # 409 REFERENCE_CONFLICT
```

**Unknown booking outcome and reconciliation.**
```bash
curl -s -X PUT $M/control/drop-booking-responses -H "Content-Type: application/json" -d '{"count":1}'
# POST /trips/$T/bookings -> 202, status "unknown", next_step points at /reconcile (the provider did accept it)
curl -s -X POST $B/trips/$T/bookings/<booking id>/reconcile -H "X-User-Id: olivia"      # by clientReference -> confirmed
# Direct provider lookups:
curl -s $M/v1/bookings/by-reference/<client_reference> -H "$P"
curl -s $M/v1/bookings/<provider booking id> -H "$P"
# Pending outcome: set it, book, then resolve at the provider and reconcile
curl -s -X PUT $M/control/booking-outcome -H "Content-Type: application/json" -d '{"outcome":"pending"}'
curl -s -X POST $M/control/bookings/<provider booking id>/resolve -H "Content-Type: application/json" -d '{"status":"confirmed"}'
```
Mock restart: with `MOCK_STATE_FILE` set, restart the mock; `by-reference` still finds the booking and idempotent replays return 200.

**Document recovery.** Delete `generated_docs/<doc id>.md`; `GET .../documents/<doc id>` then reports `failed`
("Document file is missing on disk") and `POST .../documents/<doc id>/retry` regenerates it.

**Unauthorized and read-only MCP.**
```bash
curl -s -o /dev/null -w "%{http_code}\n" $B/trips                                      # 401, no X-User-Id
curl -s -o /dev/null -w "%{http_code}\n" $M/v1/offers/offer-hotel-001                  # 401, no provider token
curl -s -o /dev/null -w "%{http_code}\n" -X POST $B/trips/$T/assistant -H "X-User-Id: sam" -H "Content-Type: application/json" -d '{"question":"hotel?"}'   # 403
```
The MCP server only registers `list_user_trips`, `get_trip_details`, `search_trip_offers`, which is checked by
`backend/tests/test_assistant_eval.py`. Write requests such as "book", "cancel", "add" are refused before any tool or LLM call.
