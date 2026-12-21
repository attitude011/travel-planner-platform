# Travel Planner Platform

Plan a trip, search offers from a (mock) travel provider, build an itinerary against a USD budget,
book with explicit confirmation, generate a Markdown trip document, and ask a **read-only** AI
assistant about the trip.

- Architecture: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Demo walkthrough (incl. failure scenarios): [docs/DEMO.md](docs/DEMO.md)

## Repository layout

| Path | Purpose |
|---|---|
| `contracts/openAPI.json` | Source of truth for the provider HTTP contract (never modified). |
| `mock-provider/` | FastAPI mock provider, port 8001, implements the contract under `/v1` plus `/control/*` fault hooks. |
| `backend/` | Main FastAPI service, port 8000: trips, RBAC, optimistic locking, booking orchestration, documents, assistant. SQLite via `sqlite3`. |
| `mcp-server/` | Read-only MCP server (stdio) exposing `list_user_trips`, `get_trip_details`, `search_trip_offers`. |
| `frontend/index.html` | Single-page HTML + vanilla JS UI, no build step. |
| `.github/copilot-instructions.md` | AI harness rules for this repo. |

## Prerequisites and setup

Python 3.12+. From the repo root:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # optional: only needed for the LLM assistant
```

## Run

Open three terminals (the MCP server is spawned by the backend, see below).

```bash
# 1. Mock provider (http://127.0.0.1:8001). Run from mock-provider/ because its package is `app`.
cd mock-provider && ../.venv/bin/python -m uvicorn app.main:app --port 8001

# 2. Backend (http://127.0.0.1:8000), run from the repo root.
.venv/bin/python -m uvicorn backend.app.main:app --port 8000

# 3. Frontend: the backend does NOT serve it. Open the file, or serve it statically:
open frontend/index.html                                  # macOS
cd frontend && ../.venv/bin/python -m http.server 5173    # then http://127.0.0.1:5173
```

The UI sends `X-User-Id` as the simulated login and talks to the "API Base URL" field
(default `http://127.0.0.1:8000`; CORS is open).

**MCP server.** `POST /trips/{trip_id}/assistant` makes the backend launch
`mcp-server/server.py` over stdio for each request (`sys.executable mcp-server/server.py`, with
`BACKEND_BASE_URL` set). To run it manually (for example with an MCP client):

```bash
BACKEND_BASE_URL=http://127.0.0.1:8000 .venv/bin/python mcp-server/server.py
```

### Configuration (environment variables)

| Variable | Default | Used by |
|---|---|---|
| `LLM_API_KEY` | empty (deterministic answers) | backend assistant |
| `LLM_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai` | backend assistant |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | backend assistant |
| `DB_PATH` | `travel_planner.db` (cwd) | backend |
| `DOCS_DIR` | `generated_docs` (cwd) | backend |
| `PROVIDER_BASE_URL` / `PROVIDER_TOKEN` | `http://127.0.0.1:8001/v1` / `travel-demo-token` | backend |
| `MOCK_PROVIDER_TOKENS` | `travel-demo-token` (comma separated) | mock provider |
| `MOCK_STATE_FILE` | unset (in-memory only) | mock provider: persists bookings/idempotency/references across restarts |
| `BACKEND_BASE_URL` | `http://127.0.0.1:8000` | mcp-server |

`.env` is read only for `LLM_*` (process environment wins; empty values are treated as unset).

## Tests and evaluations

The backend and the mock provider both name their package `app`, so a single `pytest` run from the
root cannot import both. They run separately:

```bash
# Backend + MCP deterministic suite (includes assistant evals with a stubbed tool caller)
.venv/bin/python -m pytest backend mcp-server/test_mcp.py

# Mock provider suite
cd mock-provider && ../.venv/bin/python -m pytest
```

Last run: backend + MCP `43 passed, 1 skipped`; mock provider `23 passed`. The skipped test is the live LLM eval.

**Live LLM eval** (`test_eval_live_llm_optional`) calls the real model. It is skipped unless enabled:

```bash
# .env (or exported): LLM_API_KEY=<key>, optionally LLM_BASE_URL and LLM_MODEL
RUN_LIVE_LLM_EVAL=1 .venv/bin/python -m pytest backend/tests/test_assistant_eval.py -k live_llm
```

It asserts `mode == "llm"`, `read_only is True`, and that the answer mentions the fixture hotel or
price. Cost: one chat-completion per run with a small prompt (roughly 1-2k input tokens, a few
hundred output tokens, estimated, not measured), which is a fraction of a cent on a flash-lite model.
Check your provider's current pricing.

## USD money handling and rounding

- All amounts are USD strings with two decimals and handled with `Decimal` (never `float`).
- `money()` (`backend/app/db.py`) rounds **half-up to 2 decimal places**; the rule is returned in every
  trip as `budget_summary.rounding_rule`.
- Inputs are validated as non-negative finite decimals and stored rounded (for example `10.005` becomes `10.01`).
- Offer prices are **totals for the whole party and the whole stay/segment/activity**. The provider computes
  price per traveler × travelers; the backend and UI never multiply by nights or travelers.
- Budget: `confirmed` = accepted price of confirmed bookings (locked at booking time), `estimated` = quotes of all
  other itinerary items, `remaining = budget - confirmed - estimated`. Sums are computed before rounding.

## Proposed production deployment

- **Containers**: one image per service (backend, mock/real provider adapter, MCP server) behind an API gateway / ingress with TLS.
- **Database**: migrate SQLite to managed PostgreSQL (versions become `UPDATE ... WHERE version = $n` as today; `TEXT` money to `NUMERIC(12,2)`), with a migration tool introduced at that point.
- **Auth**: replace the simulated `X-User-Id` header with OIDC/JWT validated at the gateway; the backend keeps role checks per trip.
- **Documents**: move generation from in-process `BackgroundTasks` to a queue plus worker (for example a Postgres-backed or Redis queue) and store files in object storage (S3/GCS) with signed downloads.
- **Secrets**: provider token and LLM key in a secrets manager, injected as environment variables; never in the image or repo.
- **Observability**: structured JSON logs with request IDs, metrics (booking outcomes, `unknown` booking count, provider latency/errors), tracing across backend, provider and MCP, alerts on stuck `unknown`/`waiting` states.
- **Reconciliation**: scheduled job that reconciles `unknown` and `pending` bookings automatically.

## AI development harness and usage note

- Rules for AI agents live in [`.github/copilot-instructions.md`](.github/copilot-instructions.md) (flat explicit Python, no git commands, contract file read-only, `Decimal` for money, tests per feature).
- Tools/models: GitHub Copilot CLI/agent for implementation help; Google Gemini (`gemini-3.5-flash-lite` by default) is the runtime LLM for the assistant. Any OpenAI-compatible chat endpoint can be configured through `LLM_*`.
- Verification: AI-generated code was reviewed by hand, exercised through live debugging against the running services,
  and covered by deterministic pytest suites plus an MCP stdio test that checks the tool list is read-only.
  The assistant log lines (`[ASSISTANT] LLM REQUEST/RESPONSE/ERROR`) make live LLM calls inspectable
  (the API key is never logged). The live LLM eval stays opt-in.
