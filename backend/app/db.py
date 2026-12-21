import os
import sqlite3
from decimal import ROUND_HALF_UP, Decimal

DEFAULT_DB_PATH: str = "travel_planner.db"

SCHEMA_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS trips (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        destinations TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        budget_usd TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trip_members (
        trip_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('organizer', 'editor', 'viewer')),
        PRIMARY KEY (trip_id, user_id),
        FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS itinerary_items (
        id TEXT PRIMARY KEY,
        trip_id TEXT NOT NULL,
        offer_id TEXT NOT NULL,
        category TEXT NOT NULL,
        title TEXT NOT NULL,
        start_at TEXT NOT NULL,
        end_at TEXT NOT NULL,
        price_usd TEXT NOT NULL,
        offer_revision TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        supplier_id TEXT NOT NULL,
        FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bookings (
        id TEXT PRIMARY KEY,
        trip_id TEXT NOT NULL,
        itinerary_item_id TEXT NOT NULL,
        offer_id TEXT NOT NULL,
        client_reference TEXT NOT NULL UNIQUE,
        idempotency_key TEXT NOT NULL,
        provider_booking_id TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending', 'confirmed', 'failed', 'unknown')),
        accepted_price_usd TEXT NOT NULL,
        accepted_revision TEXT NOT NULL,
        error_message TEXT,
        updated_at TEXT NOT NULL,
        FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id TEXT PRIMARY KEY,
        trip_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('waiting', 'in_progress', 'complete', 'failed')),
        file_path TEXT,
        snapshot_version INTEGER NOT NULL,
        error_message TEXT,
        created_at TEXT NOT NULL,
        FOREIGN KEY (trip_id) REFERENCES trips(id) ON DELETE CASCADE
    )
    """,
]


def get_conn() -> sqlite3.Connection:
    # Read at call time so tests can point DB_PATH at a temp file.
    conn = sqlite3.connect(os.environ.get("DB_PATH", DEFAULT_DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def money(value: str | Decimal | int) -> str:
    amount = Decimal(value)
    return str(amount.quantize(Decimal("0.00"), rounding=ROUND_HALF_UP))


def init_db() -> None:
    conn = get_conn()
    try:
        for statement in SCHEMA_STATEMENTS:
            conn.execute(statement)
        conn.commit()
    finally:
        conn.close()
