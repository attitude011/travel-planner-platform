# Architecture

## Request flow

```
Browser (frontend/index.html, X-User-Id)
        |
        v
FastAPI backend :8000 ------------> SQLite (trips, members, itinerary, bookings, documents)
   |        |                      \-> generated_docs/*.md (document snapshots)
   |        |  httpx, Bearer token
   |        +--------------------> Mock provider :8001  (/v1 contract + /control hooks)
   |
   |  POST /trips/{id}/assistant
   +--> MCP client --stdio--> mcp-server (read-only tools) --HTTP, X-User-Id--> backend
   |
   +--> LLM (OpenAI-compatible chat/completions) if LLM_API_KEY is set,
        otherwise / on any LLM error: deterministic answer built from the MCP tool output
```

## Key decisions and alternatives

| Decision | Why | Alternatives considered |
|---|---|---|
| Plain `sqlite3`, parameterized SQL | Zero setup, easy to audit | ORM/Alembic (more moving parts), Postgres now (overkill for the exercise) |
| Optimistic locking: `expected_version` in the body, `UPDATE ... WHERE version = ?`; mismatch returns `409 VERSION_CONFLICT` with `current_version` | Simple, race-free in SQL | `ETag`/`If-Match` headers (equivalent, not used), pessimistic locks |
| Booking orchestration: local `pending` row saved **before** the provider call; provider outcomes map to `confirmed`/`failed`/`pending`/`unknown` | A crash or timeout always leaves a trace to reconcile | Fire-and-forget call (loses state) |
| Offer re-read (`GET /v1/offers/{id}`) before booking; `409 OFFER_CHANGED` (with latest offer) / `OFFER_UNAVAILABLE` | User only books terms they saw | Trusting the stored quote |
| Idempotency: stable key and `client_reference` per local booking row; replay of a confirmed booking returns 200; provider enforces `Idempotency-Key` and `clientReference` uniqueness | Safe retries after timeouts | Generating a new key per retry (duplicate bookings) |
| Unknown outcome recovery: `POST /trips/{id}/bookings/{booking_id}/reconcile` calls `GET /v1/bookings/by-reference/{ref}` (404 marks failed) | Reference is known locally even without a provider id | By-id lookup (unavailable when the response was lost) |
| Documents: `waiting -> in_progress -> complete/failed`, built from an immutable snapshot taken at request time, atomic temp-file rename | Readers never see partial files; later trip edits do not change an existing document | Generating on download |
| Read-only MCP boundary: 3 tools, every call forwards `X-User-Id` to the backend, so RBAC is enforced by the same API as the UI | Assistant can never exceed the user's permissions or write | Direct DB access from the MCP server |
| Deterministic fallback | Works with no key; any handled LLM error (network, 4xx/5xx, bad body) returns the grounded answer plus a warning | Failing the request |
| Write-intent guard (`WRITE_WORDS` such as book/booking/cancel/add/edit) runs before any tool or LLM call | A write request cannot reach tools or the model | Relying on the prompt alone |

## Guarantees

- **RBAC in the API**: `require_role` checks every trip route (organizer/editor/viewer; non-members get 403, unknown trips 404). Viewers cannot mutate; search and reads are open to all members. The MCP server uses the same endpoints, so it is user-scoped.
- **Confirmed prices are locked**: a booking stores `accepted_price_usd`/`accepted_revision`; the budget uses the accepted price for confirmed bookings.
- **No double booking** of one itinerary item while a booking is `confirmed`/`pending`/`unknown`.
- **Immutable document snapshots** and atomic file writes; a `complete` document whose file is missing is detected on read/download, set to `failed` (409 on download) and can be re-created with `POST .../retry`.
- **Provider isolation**: bookings and idempotency keys are scoped per Bearer token. The mock persists accepted bookings, idempotency keys and references to `MOCK_STATE_FILE` when set.
- **Money** is `Decimal`, rounded half-up to 2 places; offer prices are party/stay totals and are never multiplied.

## Known limitations and trade-offs

- **Authentication is simulated** with a trusted `X-User-Id` header; there is no OAuth/JWT, password or session. Anyone can claim any user id.
- **SQLite is single node**: a connection per request, no horizontal scaling, no migrations (`CREATE TABLE IF NOT EXISTS` only).
- **Documents use in-process `BackgroundTasks`**: if the process dies mid-generation the row stays `waiting`/`in_progress` forever; there is no queue, worker or automatic recovery (only manual `retry` for `failed`).
- **No automatic reconciliation**: `unknown` bookings are resolved only when someone calls `/reconcile`. The backend reconciles by reference only; there is no backend endpoint that looks up by provider booking id (the provider offers `GET /v1/bookings/{id}`).
- **Provider-level `IDEMPOTENCY_CONFLICT` / `REFERENCE_CONFLICT` are not reachable through the backend**, because the backend generates references itself and keys per booking. They are demonstrated by calling the mock directly. A provider 4xx on booking is stored as `failed`.
- **Version conflicts use a body field**, not `ETag`/`If-Match`.
- **No controlled clock**: the mock uses the real clock. Fixtures are dated June 2030 (in the future); quote expiry is controlled with `PUT /control/offers/{id}` (`"expire": true`), not by moving time.
- **Mock persistence is partial**: only bookings, idempotency keys and references are saved (`MOCK_STATE_FILE`). Offers, revisions and fault settings reset on restart. Supplier `timeout` mode is reported as a `PROVIDER_TIMEOUT` warning, not an actual delay.
- **Assistant coverage gaps**: the assistant searches the trip's first destination for the trip's dates with 1 traveler and does not pass `origin`, so `transport` searches return a tool error (reported to the user). Intent detection is keyword-based.
- **Stdio MCP per request**: the backend starts a new MCP subprocess for each assistant question (simple, but slow).
- **The backend does not serve the frontend**; open `frontend/index.html` or serve it statically.
- **No linter or type-check tooling** is configured; quality relies on tests and review.
- LLM output is not validated against tool data beyond the system prompt; the deterministic answer is the grounded reference.
