"""Models, sample data, and in-memory state for the mock provider.

Offers and fault settings live in process memory and return to the fixtures
below on restart or POST /control/reset. Accepted bookings and their
idempotency/reference records are also written to the JSON file named by
MOCK_STATE_FILE (if set), so they survive a restart.

Fixture locations (matched case-insensitively):
  destinations: Lisbon, Paris, Tokyo, London
  transport origins: London, Berlin, New York, Lisbon
All trips are in June 2030, so searches stay reproducible. Quotes are valid
for 24 hours after seeding and for 15 minutes after a refresh.
Prices are per traveler; the provider multiplies by the party size.
"""

import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Category = Literal["transport", "accommodation", "activity"]
BookingStatus = Literal["pending", "confirmed", "failed"]
AMOUNT_PATTERN = r"^(0|[1-9][0-9]*)\.[0-9]{2}$"

SUPPLIERS: dict[str, list[str]] = {
    "supplier-a": ["accommodation", "activity"],
    "supplier-b": ["transport"],
    "supplier-c": ["accommodation", "transport", "activity"],
}


# ---------- contract models (camelCase matches contracts/openAPI.json) ----------


class Money(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: str = Field(pattern=AMOUNT_PATTERN)
    currency: Literal["USD"]


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: Category
    destination: str = Field(min_length=1, max_length=200)
    origin: str | None = Field(default=None, min_length=1, max_length=200)
    startsOn: date
    endsOn: date
    travelers: int = Field(ge=1, le=20)
    providerId: str | None = Field(default=None, min_length=1, max_length=128)


class Offer(BaseModel):
    id: str
    providerId: str
    category: Category
    title: str
    description: str
    destination: str
    origin: str | None = None
    startsAt: str
    endsAt: str
    travelers: int
    price: Money
    revision: str
    available: bool
    validUntil: str
    restrictions: list[str]


class SupplierWarning(BaseModel):
    providerId: str
    code: Literal["PROVIDER_UNAVAILABLE", "PROVIDER_TIMEOUT", "RATE_LIMITED"]
    message: str


class SearchResponse(BaseModel):
    offers: list[Offer]
    partial: bool
    warnings: list[SupplierWarning]
    searchedAt: str


class CreateBookingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    clientReference: str = Field(min_length=1, max_length=128)
    offerId: str = Field(min_length=1, max_length=128)
    expectedOfferRevision: str = Field(min_length=1)
    expectedPrice: Money


class BookingFailure(BaseModel):
    code: str
    message: str


class Booking(BaseModel):
    id: str
    clientReference: str
    offer: Offer
    status: BookingStatus
    createdAt: str
    updatedAt: str
    failure: BookingFailure | None = None


# ---------- control interface models (not part of the contract) ----------


class SupplierFaultRequest(BaseModel):
    mode: Literal["ok", "unavailable", "timeout", "rate_limited"]


class BookingOutcomeRequest(BaseModel):
    outcome: BookingStatus


class DropResponsesRequest(BaseModel):
    count: int = Field(ge=0, le=100)


class OfferControlRequest(BaseModel):
    available: bool | None = None
    pricePerTraveler: str | None = Field(default=None, pattern=AMOUNT_PATTERN)
    expire: bool = False


class ResolveBookingRequest(BaseModel):
    status: Literal["confirmed", "failed"]


# ---------- in-memory records ----------


class OfferRecord(BaseModel):
    offer: Offer
    price_per_traveler: Decimal
    max_travelers: int
    revision_number: int = 1


class BookingRecord(BaseModel):
    caller: str
    booking: Booking


class IdempotencyRecord(BaseModel):
    request_hash: str
    booking_id: str


class Faults(BaseModel):
    supplier_modes: dict[str, str] = {}
    booking_outcome: BookingStatus = "confirmed"
    drop_responses: int = 0


# ---------- state ----------

OFFERS: dict[str, OfferRecord] = {}
BOOKINGS: dict[str, BookingRecord] = {}
IDEMPOTENCY: dict[tuple[str, str], IdempotencyRecord] = {}  # (caller, key)
REFERENCES: dict[tuple[str, str], str] = {}  # (caller, clientReference) -> booking id
FAULTS = Faults()


def save_state() -> None:
    """Writes accepted bookings and idempotency/reference records; no-op without MOCK_STATE_FILE."""
    path = os.environ.get("MOCK_STATE_FILE", "")
    if path == "":
        return
    bookings: list[dict[str, object]] = []
    for record in BOOKINGS.values():
        bookings.append(record.model_dump(mode="json"))
    idempotency: list[dict[str, str]] = []
    for (caller, key), saved in IDEMPOTENCY.items():
        idempotency.append(
            {"caller": caller, "key": key, "request_hash": saved.request_hash, "booking_id": saved.booking_id}
        )
    references: list[dict[str, str]] = []
    for (caller, reference), booking_id in REFERENCES.items():
        references.append({"caller": caller, "reference": reference, "booking_id": booking_id})
    state = {"bookings": bookings, "idempotency": idempotency, "references": references}
    temp_path = path + ".tmp"
    with open(temp_path, "w") as handle:
        json.dump(state, handle)
    os.replace(temp_path, path)  # atomic: a crash never leaves a half-written file


def load_state() -> None:
    path = os.environ.get("MOCK_STATE_FILE", "")
    if path == "" or not os.path.isfile(path):
        return
    with open(path) as handle:
        state = json.load(handle)
    for item in state["bookings"]:
        record = BookingRecord.model_validate(item)
        BOOKINGS[record.booking.id] = record
    for item in state["idempotency"]:
        IDEMPOTENCY[(item["caller"], item["key"])] = IdempotencyRecord(
            request_hash=item["request_hash"], booking_id=item["booking_id"]
        )
    for item in state["references"]:
        REFERENCES[(item["caller"], item["reference"])] = item["booking_id"]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def money_text(amount: Decimal) -> str:
    return str(amount.quantize(Decimal("0.01")))


def revision_text(offer_id: str, revision_number: int) -> str:
    return "quote-" + offer_id + "-v" + str(revision_number)


def add_offer(
    offer_id: str,
    provider_id: str,
    category: Category,
    title: str,
    description: str,
    destination: str,
    starts_at: str,
    ends_at: str,
    max_travelers: int,
    price_per_traveler: str,
    restriction: str,
    origin: str | None = None,
) -> None:
    default_travelers = 2
    total = Decimal(price_per_traveler) * default_travelers
    offer = Offer(
        id=offer_id,
        providerId=provider_id,
        category=category,
        title=title,
        description=description,
        destination=destination,
        origin=origin,
        startsAt=starts_at,
        endsAt=ends_at,
        travelers=default_travelers,
        price=Money(amount=money_text(total), currency="USD"),
        revision=revision_text(offer_id, 1),
        available=True,
        validUntil=to_utc_text(now_utc() + timedelta(hours=24)),
        restrictions=[restriction],
    )
    OFFERS[offer_id] = OfferRecord(
        offer=offer,
        price_per_traveler=Decimal(price_per_traveler),
        max_travelers=max_travelers,
    )


def reset_state() -> None:
    OFFERS.clear()
    BOOKINGS.clear()
    IDEMPOTENCY.clear()
    REFERENCES.clear()
    FAULTS.supplier_modes = {}
    FAULTS.booking_outcome = "confirmed"
    FAULTS.drop_responses = 0

    refundable = "Non-refundable simulated booking"

    # Lisbon (UTC+01:00)
    add_offer("offer-hotel-001", "supplier-a", "accommodation", "Three-night central hotel stay",
              "One room for two travelers, breakfast included.", "Lisbon",
              "2030-06-10T15:00:00+01:00", "2030-06-13T11:00:00+01:00", 4, "210.00", refundable)
    add_offer("offer-hotel-002", "supplier-c", "accommodation", "Riverside boutique hotel",
              "Three nights near the Tagus waterfront.", "Lisbon",
              "2030-06-10T15:00:00+01:00", "2030-06-13T12:00:00+01:00", 6, "275.00", refundable)
    add_offer("offer-hotel-003", "supplier-a", "accommodation", "One-week Alfama apartment",
              "Self-catering apartment, seven nights.", "Lisbon",
              "2030-06-10T16:00:00+01:00", "2030-06-17T10:00:00+01:00", 5, "390.00", refundable)
    add_offer("offer-transport-001", "supplier-b", "transport", "Outbound flight",
              "Economy flight for the party.", "Lisbon",
              "2030-06-10T09:00:00+01:00", "2030-06-10T11:45:00+01:00", 9, "140.00",
              "Cabin baggage only", origin="London")
    add_offer("offer-transport-002", "supplier-c", "transport", "Afternoon flight",
              "Economy flight with one checked bag per traveler.", "Lisbon",
              "2030-06-10T14:30:00+01:00", "2030-06-10T17:10:00+01:00", 9, "120.00",
              "One checked bag included", origin="London")
    add_offer("offer-transport-003", "supplier-b", "transport", "Return flight",
              "Economy flight back to London.", "London",
              "2030-06-13T13:00:00+01:00", "2030-06-13T15:40:00+01:00", 9, "135.00",
              "Cabin baggage only", origin="Lisbon")
    add_offer("offer-activity-001", "supplier-a", "activity", "Alfama walking food tour",
              "Three-hour guided tasting walk.", "Lisbon",
              "2030-06-11T10:00:00+01:00", "2030-06-11T13:00:00+01:00", 12, "55.00", refundable)
    add_offer("offer-activity-002", "supplier-c", "activity", "Sintra day trip",
              "Guided day trip with palace tickets.", "Lisbon",
              "2030-06-12T09:00:00+01:00", "2030-06-12T17:00:00+01:00", 15, "80.00", refundable)

    # Paris (UTC+02:00)
    add_offer("offer-hotel-004", "supplier-a", "accommodation", "Left Bank hotel, four nights",
              "Double room near Saint-Germain, breakfast included.", "Paris",
              "2030-06-10T15:00:00+02:00", "2030-06-14T11:00:00+02:00", 4, "240.00", refundable)
    add_offer("offer-transport-004", "supplier-b", "transport", "London to Paris high-speed rail",
              "Standard class seats.", "Paris",
              "2030-06-10T08:00:00+01:00", "2030-06-10T11:20:00+02:00", 9, "110.00",
              "Seat reservation included", origin="London")
    add_offer("offer-activity-003", "supplier-c", "activity", "Seine dinner cruise",
              "Three-course dinner on a river boat.", "Paris",
              "2030-06-12T20:00:00+02:00", "2030-06-12T22:30:00+02:00", 12, "120.00", refundable)

    # Tokyo (UTC+09:00)
    add_offer("offer-hotel-005", "supplier-c", "accommodation", "Shinjuku hotel, five nights",
              "Twin room with city views.", "Tokyo",
              "2030-06-10T15:00:00+09:00", "2030-06-15T11:00:00+09:00", 4, "300.00", refundable)
    add_offer("offer-transport-005", "supplier-b", "transport", "New York to Tokyo flight",
              "Economy flight, one stop.", "Tokyo",
              "2030-06-09T11:00:00-04:00", "2030-06-10T14:30:00+09:00", 9, "1450.00",
              "One checked bag included", origin="New York")
    add_offer("offer-activity-004", "supplier-a", "activity", "Mount Fuji day trip",
              "Coach trip with lunch.", "Tokyo",
              "2030-06-12T08:00:00+09:00", "2030-06-12T19:00:00+09:00", 15, "150.00", refundable)


reset_state()
load_state()
