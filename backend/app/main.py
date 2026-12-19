"""Travel Planner API (port 8000). Step 2B: trips, roles, search proxy, itinerary, budget, bookings."""

import json
import sqlite3
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import ValidationError

from . import provider
from .db import get_conn, init_db, money
from .models import (
    AddItineraryItemRequest,
    AddMemberRequest,
    BookingOut,
    BudgetSummaryOut,
    CreateBookingApiRequest,
    CreateTripRequest,
    ItineraryItemOut,
    ItineraryWarningOut,
    MemberOut,
    OfferOut,
    OfferSearchProxyRequest,
    ProviderBooking,
    ProviderOffer,
    ProviderSearchResponse,
    SearchProxyOut,
    SearchWarningOut,
    TripDetailOut,
    TripSummaryOut,
    UpdateTripRequest,
)

EDIT_ROLES: list[str] = ["organizer", "editor"]
ALL_ROLES: list[str] = ["organizer", "editor", "viewer"]

SCHEDULING_RULES_NOTE = (
    "Overlapping items are allowed but flagged as warnings. Overlap compares the exact "
    "start/end instants (timezone offsets included); items that only touch are not overlaps."
)
PRICE_NOTICE = (
    "Prices are unconfirmed USD estimates covering the whole party and the entire "
    "segment, stay, or activity. They can change before booking."
)
ROUNDING_RULE = "USD amounts are rounded half-up to 2 decimal places."


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # async only because FastAPI's lifespan hook requires it.
    init_db()
    yield


app = FastAPI(title="Travel Planner API", version="0.1.0", lifespan=lifespan)


# ---------- dependencies ----------


def get_db() -> Iterator[sqlite3.Connection]:
    conn = get_conn()
    try:
        yield conn
    finally:
        # Closing without commit discards any half-finished write (e.g. after a 409).
        conn.close()


def get_current_user(x_user_id: str | None = Header(default=None)) -> str:
    if x_user_id is None or x_user_id.strip() == "":
        raise HTTPException(status_code=401, detail="X-User-Id header is required")
    return x_user_id.strip()


def require_role(
    conn: sqlite3.Connection, trip_id: str, user_id: str, allowed_roles: list[str]
) -> str:
    trip = conn.execute("SELECT id FROM trips WHERE id = ?", (trip_id,)).fetchone()
    if trip is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    member = conn.execute(
        "SELECT role FROM trip_members WHERE trip_id = ? AND user_id = ?", (trip_id, user_id)
    ).fetchone()
    if member is None:
        raise HTTPException(status_code=403, detail="You are not a member of this trip")
    if member["role"] not in allowed_roles:
        raise HTTPException(status_code=403, detail="Your role cannot perform this action")
    return member["role"]


# ---------- validation helpers ----------


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_amount(text: str, field_name: str) -> Decimal:
    try:
        amount = Decimal(text.strip())
    except InvalidOperation:
        raise HTTPException(status_code=422, detail=field_name + " must be a decimal amount")
    if not amount.is_finite() or amount < 0:
        raise HTTPException(
            status_code=422, detail=field_name + " must be a non-negative decimal amount"
        )
    return amount


def parse_instant(text: str, field_name: str) -> datetime:
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=422, detail=field_name + " must be an ISO 8601 date-time")
    if value.tzinfo is None:
        raise HTTPException(status_code=422, detail=field_name + " must include a timezone offset")
    return value


def clean_destinations(destinations: list[str]) -> list[str]:
    cleaned: list[str] = []
    for name in destinations:
        stripped = name.strip()
        if stripped == "":
            raise HTTPException(status_code=422, detail="destinations must not contain blank names")
        cleaned.append(stripped)
    if len(cleaned) == 0:
        raise HTTPException(status_code=422, detail="destinations must not be empty")
    return cleaned


def check_date_order(start_date: date, end_date: date) -> None:
    if start_date > end_date:
        raise HTTPException(status_code=422, detail="start_date must be on or before end_date")


def version_conflict(conn: sqlite3.Connection, trip_id: str) -> HTTPException:
    row = conn.execute("SELECT version FROM trips WHERE id = ?", (trip_id,)).fetchone()
    return HTTPException(
        status_code=409,
        detail={
            "code": "VERSION_CONFLICT",
            "message": "The trip changed since you loaded it; reload and retry.",
            "current_version": row["version"],
        },
    )


def bump_version(conn: sqlite3.Connection, trip_id: str, expected_version: int) -> None:
    """Optimistic lock: succeeds only if the trip is still at expected_version."""
    cursor = conn.execute(
        "UPDATE trips SET version = version + 1 WHERE id = ? AND version = ?",
        (trip_id, expected_version),
    )
    if cursor.rowcount == 0:
        raise version_conflict(conn, trip_id)


# ---------- trip detail builders ----------


def load_members(conn: sqlite3.Connection, trip_id: str) -> list[MemberOut]:
    rows = conn.execute(
        "SELECT user_id, role FROM trip_members WHERE trip_id = ? ORDER BY user_id", (trip_id,)
    ).fetchall()
    members: list[MemberOut] = []
    for row in rows:
        members.append(MemberOut(user_id=row["user_id"], role=row["role"]))
    return members


def item_start_key(item: ItineraryItemOut) -> datetime:
    return datetime.fromisoformat(item.start_at)


def load_itinerary(conn: sqlite3.Connection, trip_id: str) -> list[ItineraryItemOut]:
    rows = conn.execute("SELECT * FROM itinerary_items WHERE trip_id = ?", (trip_id,)).fetchall()
    items: list[ItineraryItemOut] = []
    for row in rows:
        items.append(
            ItineraryItemOut(
                id=row["id"],
                offer_id=row["offer_id"],
                category=row["category"],
                title=row["title"],
                start_at=row["start_at"],
                end_at=row["end_at"],
                price_usd=row["price_usd"],
                offer_revision=row["offer_revision"],
                valid_until=row["valid_until"],
                supplier_id=row["supplier_id"],
            )
        )
    return sorted(items, key=item_start_key)


def booking_row_to_out(row: sqlite3.Row, next_step: str | None = None) -> BookingOut:
    return BookingOut(
        id=row["id"],
        trip_id=row["trip_id"],
        itinerary_item_id=row["itinerary_item_id"],
        offer_id=row["offer_id"],
        client_reference=row["client_reference"],
        idempotency_key=row["idempotency_key"],
        provider_booking_id=row["provider_booking_id"],
        status=row["status"],
        accepted_price_usd=row["accepted_price_usd"],
        accepted_revision=row["accepted_revision"],
        error_message=row["error_message"],
        updated_at=row["updated_at"],
        next_step=next_step,
    )


def load_bookings(conn: sqlite3.Connection, trip_id: str) -> list[BookingOut]:
    rows = conn.execute(
        "SELECT * FROM bookings WHERE trip_id = ? ORDER BY updated_at, id", (trip_id,)
    ).fetchall()
    bookings: list[BookingOut] = []
    for row in rows:
        bookings.append(booking_row_to_out(row))
    return bookings


def build_warnings(
    items: list[ItineraryItemOut], bookings: list[BookingOut]
) -> list[ItineraryWarningOut]:
    warnings: list[ItineraryWarningOut] = []
    now = now_utc()
    confirmed_item_ids: list[str] = []
    for booking in bookings:
        if booking.status == "confirmed":
            confirmed_item_ids.append(booking.itinerary_item_id)
    for item in items:
        if item.id in confirmed_item_ids:
            continue
        if datetime.fromisoformat(item.valid_until) <= now:
            warnings.append(
                ItineraryWarningOut(
                    warning_type="expired_quote",
                    message="The quote for '" + item.title + "' has expired; refresh it before booking.",
                    item_ids=[item.id],
                )
            )
    for first_index in range(len(items)):
        for second_index in range(first_index + 1, len(items)):
            first = items[first_index]
            second = items[second_index]
            first_start = datetime.fromisoformat(first.start_at)
            first_end = datetime.fromisoformat(first.end_at)
            second_start = datetime.fromisoformat(second.start_at)
            second_end = datetime.fromisoformat(second.end_at)
            if first_start < second_end and second_start < first_end:
                warnings.append(
                    ItineraryWarningOut(
                        warning_type="overlap",
                        message="'" + first.title + "' overlaps with '" + second.title + "'.",
                        item_ids=[first.id, second.id],
                    )
                )
    return warnings


def build_budget(
    conn: sqlite3.Connection, trip_id: str, budget_usd: str, items: list[ItineraryItemOut]
) -> BudgetSummaryOut:
    """Confirmed = accepted price of confirmed bookings; estimated = every other item's quote."""
    confirmed_total = Decimal("0")
    confirmed_item_ids: list[str] = []
    rows = conn.execute(
        "SELECT itinerary_item_id, accepted_price_usd FROM bookings "
        "WHERE trip_id = ? AND status = 'confirmed'",
        (trip_id,),
    ).fetchall()
    for row in rows:
        confirmed_total += Decimal(row["accepted_price_usd"])
        confirmed_item_ids.append(row["itinerary_item_id"])

    estimated_total = Decimal("0")
    for item in items:
        if item.id not in confirmed_item_ids:
            estimated_total += Decimal(item.price_usd)

    planned_total = confirmed_total + estimated_total
    remaining = Decimal(budget_usd) - planned_total
    return BudgetSummaryOut(
        budget_usd=money(budget_usd),
        confirmed_usd=money(confirmed_total),
        estimated_usd=money(estimated_total),
        total_planned_usd=money(planned_total),
        remaining_usd=money(remaining),
        rounding_rule=ROUNDING_RULE,
    )


def build_trip_detail(conn: sqlite3.Connection, trip_id: str, role: str) -> TripDetailOut:
    trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
    items = load_itinerary(conn, trip_id)
    bookings = load_bookings(conn, trip_id)
    return TripDetailOut(
        id=trip["id"],
        title=trip["title"],
        destinations=json.loads(trip["destinations"]),
        start_date=trip["start_date"],
        end_date=trip["end_date"],
        budget_usd=trip["budget_usd"],
        version=trip["version"],
        your_role=role,
        created_at=trip["created_at"],
        members=load_members(conn, trip_id),
        itinerary=items,
        warnings=build_warnings(items, bookings),
        bookings=bookings,
        scheduling_rules_note=SCHEDULING_RULES_NOTE,
        budget_summary=build_budget(conn, trip_id, trip["budget_usd"], items),
    )


# ---------- routes ----------


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/trips", response_model=TripDetailOut, status_code=201)
def create_trip(
    request: CreateTripRequest,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> TripDetailOut:
    destinations = clean_destinations(request.destinations)
    check_date_order(request.start_date, request.end_date)
    budget = parse_amount(request.budget_usd, "budget_usd")

    trip_id = "trip-" + uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO trips (id, title, destinations, start_date, end_date, budget_usd, "
        "version, created_at) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
        (
            trip_id,
            request.title.strip(),
            json.dumps(destinations),
            request.start_date.isoformat(),
            request.end_date.isoformat(),
            money(budget),
            now_utc().isoformat(),
        ),
    )
    conn.execute(
        "INSERT INTO trip_members (trip_id, user_id, role) VALUES (?, ?, 'organizer')",
        (trip_id, user_id),
    )
    conn.commit()
    return build_trip_detail(conn, trip_id, "organizer")


@app.get("/trips", response_model=list[TripSummaryOut])
def list_trips(
    user_id: str = Depends(get_current_user), conn: sqlite3.Connection = Depends(get_db)
) -> list[TripSummaryOut]:
    rows = conn.execute(
        "SELECT t.*, m.role AS your_role FROM trips t "
        "JOIN trip_members m ON m.trip_id = t.id WHERE m.user_id = ? "
        "ORDER BY t.start_date, t.id",
        (user_id,),
    ).fetchall()
    trips: list[TripSummaryOut] = []
    for row in rows:
        trips.append(
            TripSummaryOut(
                id=row["id"],
                title=row["title"],
                destinations=json.loads(row["destinations"]),
                start_date=row["start_date"],
                end_date=row["end_date"],
                budget_usd=row["budget_usd"],
                version=row["version"],
                your_role=row["your_role"],
            )
        )
    return trips


@app.get("/trips/{trip_id}", response_model=TripDetailOut)
def get_trip(
    trip_id: str,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> TripDetailOut:
    role = require_role(conn, trip_id, user_id, ALL_ROLES)
    return build_trip_detail(conn, trip_id, role)


@app.patch("/trips/{trip_id}", response_model=TripDetailOut)
def update_trip(
    trip_id: str,
    request: UpdateTripRequest,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> TripDetailOut:
    role = require_role(conn, trip_id, user_id, EDIT_ROLES)
    current = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()

    title = current["title"]
    if request.title is not None:
        title = request.title.strip()
    destinations_text = current["destinations"]
    if request.destinations is not None:
        destinations_text = json.dumps(clean_destinations(request.destinations))
    start_date = date.fromisoformat(current["start_date"])
    if request.start_date is not None:
        start_date = request.start_date
    end_date = date.fromisoformat(current["end_date"])
    if request.end_date is not None:
        end_date = request.end_date
    budget_text = current["budget_usd"]
    if request.budget_usd is not None:
        budget_text = money(parse_amount(request.budget_usd, "budget_usd"))
    check_date_order(start_date, end_date)

    cursor = conn.execute(
        "UPDATE trips SET title = ?, destinations = ?, start_date = ?, end_date = ?, "
        "budget_usd = ?, version = version + 1 WHERE id = ? AND version = ?",
        (
            title,
            destinations_text,
            start_date.isoformat(),
            end_date.isoformat(),
            budget_text,
            trip_id,
            request.expected_version,
        ),
    )
    if cursor.rowcount == 0:
        raise version_conflict(conn, trip_id)
    conn.commit()
    return build_trip_detail(conn, trip_id, role)


@app.post("/trips/{trip_id}/members", response_model=MemberOut)
def add_member(
    trip_id: str,
    request: AddMemberRequest,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> MemberOut:
    require_role(conn, trip_id, user_id, ["organizer"])
    member_id = request.user_id.strip()
    if member_id == "":
        raise HTTPException(status_code=422, detail="user_id must not be blank")
    existing = conn.execute(
        "SELECT role FROM trip_members WHERE trip_id = ? AND user_id = ?", (trip_id, member_id)
    ).fetchone()
    if existing is not None and existing["role"] == "organizer":
        raise HTTPException(status_code=409, detail="The organizer's role cannot be changed")
    conn.execute(
        "INSERT INTO trip_members (trip_id, user_id, role) VALUES (?, ?, ?) "
        "ON CONFLICT(trip_id, user_id) DO UPDATE SET role = excluded.role",
        (trip_id, member_id, request.role),
    )
    conn.commit()
    return MemberOut(user_id=member_id, role=request.role)


def to_search_failure(code: str, message: str) -> SearchProxyOut:
    return SearchProxyOut(
        search_status="failed",
        offers=[],
        warnings=[SearchWarningOut(provider_id="provider", code=code, message=message)],
        searched_at=now_utc().isoformat(),
        price_notice=PRICE_NOTICE,
    )


@app.post("/trips/{trip_id}/offers/search", response_model=SearchProxyOut)
def search_offers(
    trip_id: str,
    request: OfferSearchProxyRequest,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> SearchProxyOut:
    require_role(conn, trip_id, user_id, ALL_ROLES)
    payload = request.model_dump(mode="json", exclude_none=True)
    response = provider.search_offers(payload)

    if response.status_code == 400:
        raise HTTPException(status_code=400, detail=str(response.body.get("message", "Bad request")))
    if response.status_code != 200:
        code = str(response.body.get("code", "PROVIDER_ERROR"))
        message = str(response.body.get("message", "The provider search failed."))
        return to_search_failure(code, message)

    try:
        parsed = ProviderSearchResponse.model_validate(response.body)
    except ValidationError:
        return to_search_failure("INVALID_PROVIDER_RESPONSE", "The provider returned an unexpected body.")

    offers: list[OfferOut] = []
    for offer in parsed.offers:
        offers.append(
            OfferOut(
                offer_id=offer.id,
                supplier_id=offer.providerId,
                category=offer.category,
                title=offer.title,
                description=offer.description,
                destination=offer.destination,
                origin=offer.origin,
                start_at=offer.startsAt,
                end_at=offer.endsAt,
                travelers=offer.travelers,
                price_usd=offer.price.amount,
                offer_revision=offer.revision,
                available=offer.available,
                valid_until=offer.validUntil,
                restrictions=offer.restrictions,
            )
        )
    warnings: list[SearchWarningOut] = []
    for warning in parsed.warnings:
        warnings.append(
            SearchWarningOut(
                provider_id=warning.providerId, code=warning.code, message=warning.message
            )
        )

    if parsed.partial:
        search_status = "partial"
    elif len(offers) == 0:
        search_status = "empty"
    else:
        search_status = "complete"
    return SearchProxyOut(
        search_status=search_status,
        offers=offers,
        warnings=warnings,
        searched_at=parsed.searchedAt,
        price_notice=PRICE_NOTICE,
    )


@app.post("/trips/{trip_id}/itinerary", response_model=TripDetailOut, status_code=201)
def add_itinerary_item(
    trip_id: str,
    request: AddItineraryItemRequest,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> TripDetailOut:
    role = require_role(conn, trip_id, user_id, EDIT_ROLES)
    start_at = parse_instant(request.start_at, "start_at")
    end_at = parse_instant(request.end_at, "end_at")
    parse_instant(request.valid_until, "valid_until")
    if end_at <= start_at:
        raise HTTPException(status_code=422, detail="end_at must be after start_at")
    price = parse_amount(request.price_usd, "price_usd")

    bump_version(conn, trip_id, request.expected_version)
    conn.execute(
        "INSERT INTO itinerary_items (id, trip_id, offer_id, category, title, start_at, "
        "end_at, price_usd, offer_revision, valid_until, supplier_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "item-" + uuid.uuid4().hex[:12],
            trip_id,
            request.offer_id,
            request.category,
            request.title,
            request.start_at,
            request.end_at,
            money(price),
            request.offer_revision,
            request.valid_until,
            request.supplier_id,
        ),
    )
    conn.commit()
    return build_trip_detail(conn, trip_id, role)


@app.delete("/trips/{trip_id}/itinerary/{item_id}", response_model=TripDetailOut)
def delete_itinerary_item(
    trip_id: str,
    item_id: str,
    expected_version: int = Query(ge=1),
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> TripDetailOut:
    role = require_role(conn, trip_id, user_id, EDIT_ROLES)
    item = conn.execute(
        "SELECT id FROM itinerary_items WHERE id = ? AND trip_id = ?", (item_id, trip_id)
    ).fetchone()
    if item is None:
        raise HTTPException(status_code=404, detail="Itinerary item not found")
    # A live booking must not lose the item it refers to.
    booking = conn.execute(
        "SELECT id FROM bookings WHERE itinerary_item_id = ? AND status != 'failed'", (item_id,)
    ).fetchone()
    if booking is not None:
        raise HTTPException(status_code=409, detail="This item has a booking and cannot be removed")

    bump_version(conn, trip_id, expected_version)
    conn.execute("DELETE FROM itinerary_items WHERE id = ?", (item_id,))
    conn.commit()
    return build_trip_detail(conn, trip_id, role)


# ---------- bookings ----------

RECONCILE_NEXT_STEP = "Provider outcome unknown. Call POST /trips/{trip_id}/bookings/{booking_id}/reconcile."


def offer_to_out(offer: ProviderOffer) -> OfferOut:
    return OfferOut(
        offer_id=offer.id,
        supplier_id=offer.providerId,
        category=offer.category,
        title=offer.title,
        description=offer.description,
        destination=offer.destination,
        origin=offer.origin,
        start_at=offer.startsAt,
        end_at=offer.endsAt,
        travelers=offer.travelers,
        price_usd=offer.price.amount,
        offer_revision=offer.revision,
        available=offer.available,
        valid_until=offer.validUntil,
        restrictions=offer.restrictions,
    )


def provider_error_message(body: dict[str, object], fallback: str) -> str:
    return str(body.get("message", fallback))


def update_booking_row(
    conn: sqlite3.Connection,
    booking_id: str,
    status: str,
    provider_booking_id: str | None,
    error_message: str | None,
) -> sqlite3.Row:
    conn.execute(
        "UPDATE bookings SET status = ?, provider_booking_id = ?, error_message = ?, "
        "updated_at = ? WHERE id = ?",
        (status, provider_booking_id, error_message, now_utc().isoformat(), booking_id),
    )
    conn.commit()
    return conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()


def check_fresh_offer(item: sqlite3.Row, request: CreateBookingApiRequest, expected_price: str) -> None:
    """Re-reads the offer so the user only books terms they have actually seen."""
    response = provider.get_offer(item["offer_id"])
    if response.status_code != 200:
        raise HTTPException(status_code=503, detail="Could not verify the offer with the provider")
    try:
        offer = ProviderOffer.model_validate(response.body)
        valid_until = datetime.fromisoformat(offer.validUntil)
    except (ValidationError, ValueError):
        raise HTTPException(status_code=503, detail="The provider returned an unexpected offer")

    if not offer.available:
        raise HTTPException(
            status_code=409,
            detail={"code": "OFFER_UNAVAILABLE", "message": "This offer is no longer available."},
        )
    if (
        offer.revision != request.expected_revision
        or offer.price.amount != expected_price
        or valid_until <= now_utc()
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "OFFER_CHANGED",
                "message": "The offer changed since you reviewed it.",
                "latest_offer": offer_to_out(offer).model_dump(mode="json"),
            },
        )


@app.post("/trips/{trip_id}/bookings", response_model=BookingOut, status_code=201)
def create_booking(
    trip_id: str,
    request: CreateBookingApiRequest,
    response: Response,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> BookingOut:
    require_role(conn, trip_id, user_id, EDIT_ROLES)
    if not request.confirmed_terms:
        raise HTTPException(status_code=400, detail="confirmed_terms must be true to book")
    expected_price = money(parse_amount(request.expected_price_usd, "expected_price_usd"))
    item = conn.execute(
        "SELECT * FROM itinerary_items WHERE id = ? AND trip_id = ?",
        (request.itinerary_item_id, trip_id),
    ).fetchone()
    if item is None:
        raise HTTPException(status_code=404, detail="Itinerary item not found")

    # Idempotency: the same key for the same item always maps to the same local row.
    existing: sqlite3.Row | None = None
    if request.idempotency_key is not None:
        existing = conn.execute(
            "SELECT * FROM bookings WHERE trip_id = ? AND itinerary_item_id = ? "
            "AND idempotency_key = ?",
            (trip_id, request.itinerary_item_id, request.idempotency_key),
        ).fetchone()

    is_replay = existing is not None
    if existing is not None:
        if existing["status"] == "confirmed":
            response.status_code = 200
            return booking_row_to_out(existing)
        booking_id = existing["id"]
        client_reference = existing["client_reference"]
        idempotency_key = existing["idempotency_key"]
        offer_revision = existing["accepted_revision"]
        offer_price = existing["accepted_price_usd"]
        conn.execute(
            "UPDATE bookings SET status = 'pending', updated_at = ? WHERE id = ?",
            (now_utc().isoformat(), booking_id),
        )
        conn.commit()
    else:
        blocking = conn.execute(
            "SELECT id FROM bookings WHERE itinerary_item_id = ? "
            "AND status IN ('confirmed', 'pending', 'unknown')",
            (request.itinerary_item_id,),
        ).fetchone()
        if blocking is not None:
            raise HTTPException(
                status_code=409,
                detail="This item already has an active booking; reconcile or review it first",
            )
        check_fresh_offer(item, request, expected_price)

        booking_id = "booking-" + uuid.uuid4().hex[:12]
        client_reference = "ref-" + uuid.uuid4().hex[:16]
        idempotency_key = request.idempotency_key or "key-" + uuid.uuid4().hex
        offer_revision = request.expected_revision
        offer_price = expected_price
        # Saved before the provider call so a crash or timeout still leaves a trace to reconcile.
        conn.execute(
            "INSERT INTO bookings (id, trip_id, itinerary_item_id, offer_id, client_reference, "
            "idempotency_key, provider_booking_id, status, accepted_price_usd, "
            "accepted_revision, error_message, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL, 'pending', ?, ?, NULL, ?)",
            (
                booking_id,
                trip_id,
                request.itinerary_item_id,
                item["offer_id"],
                client_reference,
                idempotency_key,
                offer_price,
                offer_revision,
                now_utc().isoformat(),
            ),
        )
        conn.commit()

    payload: dict[str, object] = {
        "clientReference": client_reference,
        "offerId": item["offer_id"],
        "expectedOfferRevision": offer_revision,
        "expectedPrice": {"amount": offer_price, "currency": "USD"},
    }
    provider_response = provider.create_booking(payload, idempotency_key)
    status_code = provider_response.status_code
    success_status = 201
    if is_replay:
        success_status = 200

    if status_code == 200 or status_code == 201:
        try:
            provider_booking = ProviderBooking.model_validate(provider_response.body)
        except ValidationError:
            row = update_booking_row(
                conn, booking_id, "unknown", None, "The provider returned an unexpected booking body"
            )
            response.status_code = 202
            return booking_row_to_out(row, RECONCILE_NEXT_STEP)
        error_message: str | None = None
        if provider_booking.failure is not None:
            error_message = provider_booking.failure.message
        row = update_booking_row(
            conn, booking_id, provider_booking.status, provider_booking.id, error_message
        )
        response.status_code = success_status
        return booking_row_to_out(row)

    if status_code == 400 or status_code == 404 or status_code == 409:
        message = provider_error_message(provider_response.body, "The provider rejected the booking")
        row = update_booking_row(conn, booking_id, "failed", None, message)
        response.status_code = success_status
        return booking_row_to_out(row)

    message = provider_error_message(provider_response.body, "The provider did not answer")
    row = update_booking_row(
        conn, booking_id, "unknown", None, "Provider status " + str(status_code) + ": " + message
    )
    response.status_code = 202
    return booking_row_to_out(row, RECONCILE_NEXT_STEP)


@app.post("/trips/{trip_id}/bookings/{booking_id}/reconcile", response_model=BookingOut)
def reconcile_booking(
    trip_id: str,
    booking_id: str,
    user_id: str = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_db),
) -> BookingOut:
    require_role(conn, trip_id, user_id, EDIT_ROLES)
    booking = conn.execute(
        "SELECT * FROM bookings WHERE id = ? AND trip_id = ?", (booking_id, trip_id)
    ).fetchone()
    if booking is None:
        raise HTTPException(status_code=404, detail="Booking not found")

    provider_response = provider.get_booking_by_reference(booking["client_reference"])
    if provider_response.status_code == 200:
        try:
            provider_booking = ProviderBooking.model_validate(provider_response.body)
        except ValidationError:
            raise HTTPException(status_code=503, detail="The provider returned an unexpected body")
        error_message: str | None = None
        if provider_booking.failure is not None:
            error_message = provider_booking.failure.message
        row = update_booking_row(
            conn, booking_id, provider_booking.status, provider_booking.id, error_message
        )
        return booking_row_to_out(row)

    if provider_response.status_code == 404:
        row = update_booking_row(
            conn, booking_id, "failed", None, "No booking found at provider during reconciliation"
        )
        return booking_row_to_out(row)

    # Status stays as it was (unknown/pending) so the user can retry reconciliation.
    raise HTTPException(status_code=503, detail="The provider is unavailable; try reconciling again")
