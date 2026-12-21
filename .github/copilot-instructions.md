# Project Architecture & Engineering Rules

## Git & Version Control (STRICTLY FORBIDDEN)
- **NEVER run any `git` command** (`git add`, `git commit`, `git push`, `git pull`, `git checkout`, `git branch`, `git reset`, `git rebase`, `git stash`, `git rm`, or any other `git` subcommand).
- **NEVER modify `.git/` or suggest automated commits/pushes.**
- All version control operations are strictly manual and handled exclusively by the developer.

## Tech Stack
- **Language & Runtime:** Python 3.12+ for `mock-provider`, `backend`, and `mcp-server`; lightweight single-page HTML + vanilla JavaScript UI in `frontend/` (no build step).
- **Web Framework:** FastAPI + Pydantic v2 + Uvicorn.
- **Database:** Python built-in `sqlite3` (persisted to disk) with explicit parameterized SQL queries (`?` placeholders) and `sqlite3.Row` named column access. Do NOT use SQLAlchemy, ORMs, or Alembic.
- **HTTP Client:** Synchronous `httpx.Client` for backend-to-mock communication.
- **Testing:** `pytest` + `fastapi.testclient`.

## Code Clarity & Maintainability (Mandatory — Plain, Explicit Python)
- Write straightforward, imperative, easy-to-audit code that any backend engineer can trace line by line.
- Prefer explicit `for` loops, clear `if/else` branches, and small named helper functions over clever Python idioms.
- **STRICTLY AVOID:** nested list/dict comprehensions, walrus operator (`:=`), `lambda`, `map`/`filter`, `*args`/`**kwargs` forwarding, custom decorators, metaclasses, dynamic `getattr`/`setattr`, and wildcard imports (`from x import *`).
- Use explicit type annotations on EVERY function parameter and return value. Prefer Pydantic models over untyped `dict[str, Any]` payloads.
- Keep module structure flat and predictable (e.g., `main.py`, `models.py`, `db.py`, `service.py`). No abstract base classes (ABC), factories, or unnecessary wrapper layers.
- Add concise comments ONLY where explaining non-obvious business invariants (optimistic locking, idempotency, unknown-state recovery).

## Concurrency Model
- Use plain synchronous `def` for FastAPI route handlers, database helpers, and `httpx.Client` calls so FastAPI runs them safely in its threadpool without event-loop blocking risks.
- Use `async def` ONLY where strictly required by a library (such as MCP SDK handlers in `mcp-server/`).

## Architecture Boundaries
- `contracts/openAPI.json`: Source of truth for the Mock Provider HTTP contract. Never modify this file.
- `mock-provider/`: Standalone FastAPI service (port 8001) strictly implementing `contracts/openAPI.json` with in-memory storage for offers, bookings, and idempotency keys (resettable via `/control/reset`), plus controlled fault-injection hooks for recovery testing.
- `backend/`: Main FastAPI service (port 8000) handling trips, role-based access control, optimistic locking, resilient booking orchestration with unknown-state recovery, and background trip document generation (Markdown snapshots persisted to disk).
- `mcp-server/`: Read-only MCP tools exposing trip/booking state to the assistant.
- `frontend/`: Lightweight single-page HTML + vanilla JavaScript UI (no build step) consuming `backend/`.

## Strict Engineering Standards
- Always use `Decimal` (never `float`) for monetary amounts (USD) and prices.
- Use Pydantic models for request/response validation and FastAPI `Depends()` for auth/DB helpers.
- Never hardcode secrets or API keys; read configuration from environment variables with `.env.example` documented.
- Every feature must include focused `pytest` tests covering happy paths and edge cases (`409` conflicts, idempotency replay, auth failures).
