from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Category = Literal["transport", "accommodation", "activity"]


# ---------- requests ----------


class CreateTripRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    destinations: list[str]
    start_date: date
    end_date: date
    budget_usd: str


class UpdateTripRequest(BaseModel):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    destinations: list[str] | None = None
    start_date: date | None = None
    end_date: date | None = None
    budget_usd: str | None = None


class AddMemberRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    role: Literal["editor", "viewer"]


class OfferSearchProxyRequest(BaseModel):
    """Field names match SearchRequest in contracts/openAPI.json."""

    model_config = ConfigDict(extra="forbid")

    category: Category
    destination: str = Field(min_length=1, max_length=200)
    origin: str | None = Field(default=None, min_length=1, max_length=200)
    startsOn: date
    endsOn: date
    travelers: int = Field(ge=1, le=20)
    providerId: str | None = Field(default=None, min_length=1, max_length=128)


class AddItineraryItemRequest(BaseModel):
    expected_version: int = Field(ge=1)
    offer_id: str = Field(min_length=1, max_length=128)
    category: Category
    title: str = Field(min_length=1)
    start_at: str
    end_at: str
    price_usd: str
    offer_revision: str = Field(min_length=1)
    valid_until: str
    supplier_id: str = Field(min_length=1, max_length=128)


class CreateBookingApiRequest(BaseModel):
    itinerary_item_id: str
    confirmed_terms: bool
    expected_price_usd: str
    expected_revision: str
    idempotency_key: str | None = None


# ---------- responses ----------


class MemberOut(BaseModel):
    user_id: str
    role: str


class ItineraryItemOut(BaseModel):
    id: str
    offer_id: str
    category: str
    title: str
    start_at: str
    end_at: str
    price_usd: str
    offer_revision: str
    valid_until: str
    supplier_id: str


class ItineraryWarningOut(BaseModel):
    warning_type: Literal["overlap", "expired_quote"]
    message: str
    item_ids: list[str]


class BookingOut(BaseModel):
    id: str
    trip_id: str
    itinerary_item_id: str
    offer_id: str
    client_reference: str
    idempotency_key: str
    provider_booking_id: str | None
    status: Literal["pending", "confirmed", "failed", "unknown"]
    accepted_price_usd: str
    accepted_revision: str
    error_message: str | None
    updated_at: str
    next_step: str | None = None


class DocumentOut(BaseModel):
    id: str
    trip_id: str
    status: Literal["waiting", "in_progress", "complete", "failed"]
    snapshot_version: int
    error_message: str | None
    created_at: str
    download_url: str | None = None


class BudgetSummaryOut(BaseModel):
    budget_usd: str
    confirmed_usd: str
    estimated_usd: str
    total_planned_usd: str
    remaining_usd: str
    rounding_rule: str


class TripSummaryOut(BaseModel):
    id: str
    title: str
    destinations: list[str]
    start_date: str
    end_date: str
    budget_usd: str
    version: int
    your_role: str


class TripDetailOut(TripSummaryOut):
    created_at: str
    members: list[MemberOut]
    itinerary: list[ItineraryItemOut]
    warnings: list[ItineraryWarningOut]
    bookings: list[BookingOut]
    documents: list[DocumentOut]
    scheduling_rules_note: str
    budget_summary: BudgetSummaryOut


class OfferOut(BaseModel):
    """An offer in this API's naming; fields line up with AddItineraryItemRequest."""

    offer_id: str
    supplier_id: str
    category: str
    title: str
    description: str
    destination: str
    origin: str | None = None
    start_at: str
    end_at: str
    travelers: int
    price_usd: str
    offer_revision: str
    available: bool
    valid_until: str
    restrictions: list[str]


class SearchWarningOut(BaseModel):
    provider_id: str
    code: str
    message: str


class SearchProxyOut(BaseModel):
    search_status: Literal["complete", "partial", "empty", "failed"]
    offers: list[OfferOut]
    warnings: list[SearchWarningOut]
    searched_at: str
    price_notice: str


# ---------- provider response shapes (what we read from the mock provider) ----------


class ProviderMoney(BaseModel):
    amount: str
    currency: str


class ProviderOffer(BaseModel):
    id: str
    providerId: str
    category: str
    title: str
    description: str
    destination: str
    origin: str | None = None
    startsAt: str
    endsAt: str
    travelers: int
    price: ProviderMoney
    revision: str
    available: bool
    validUntil: str
    restrictions: list[str] = []


class ProviderWarning(BaseModel):
    providerId: str
    code: str
    message: str


class ProviderSearchResponse(BaseModel):
    offers: list[ProviderOffer]
    partial: bool
    warnings: list[ProviderWarning]
    searchedAt: str


class ProviderBookingFailure(BaseModel):
    code: str
    message: str


class ProviderBooking(BaseModel):
    id: str
    clientReference: str
    offer: ProviderOffer
    status: Literal["pending", "confirmed", "failed"]
    createdAt: str
    updatedAt: str
    failure: ProviderBookingFailure | None = None


# ---------- assistant ----------


class AssistantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500)
    category: Literal["accommodation", "transport", "activity"] | None = None


class AssistantToolCallOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    ok: bool
    summary: str


class AssistantResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str
    mode: Literal["deterministic", "llm"]
    read_only: bool = True
    tools_called: list[AssistantToolCallOut]
    warnings: list[str]
