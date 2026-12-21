"""Mock travel provider (port 8001), implementing contracts/openAPI.json under /v1.

Run from mock-provider/:  uvicorn app.main:app --port 8001
Offers and faults are in memory; bookings persist if MOCK_STATE_FILE is set (see data.py). /control endpoints are for demos and tests
only and are not part of the public contract.
"""

import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .data import (
    BOOKINGS,
    FAULTS,
    IDEMPOTENCY,
    OFFERS,
    REFERENCES,
    SUPPLIERS,
    Booking,
    BookingFailure,
    BookingOutcomeRequest,
    BookingRecord,
    CreateBookingRequest,
    DropResponsesRequest,
    IdempotencyRecord,
    Offer,
    OfferControlRequest,
    OfferRecord,
    ResolveBookingRequest,
    SearchRequest,
    SearchResponse,
    SupplierFaultRequest,
    SupplierWarning,
    money_text,
    now_utc,
    reset_state,
    save_state,
    revision_text,
    to_utc_text,
)

app = FastAPI(title="Travel Provider Mock API", version="0.1.0")

# Handlers run in FastAPI's threadpool; one lock keeps check-then-write atomic.
LOCK = threading.Lock()
REFRESH_MINUTES = 15
OFFER_CHANGED_MESSAGE = "Price, quote revision, or quote validity changed; review the latest offer."
DECLINED = BookingFailure(
    code="SUPPLIER_DECLINED", message="The supplier declined the booking after acceptance."
)


class ProviderError(Exception):
    def __init__(self, status_code: int, code: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retry_after = retry_after


@app.exception_handler(ProviderError)
def handle_provider_error(request: Request, error: ProviderError) -> JSONResponse:
    headers: dict[str, str] = {}
    if error.retry_after is not None:
        headers["Retry-After"] = str(error.retry_after)
    body = {
        "code": error.code,
        "message": error.message,
        "requestId": "request-" + uuid.uuid4().hex[:12],
    }
    return JSONResponse(status_code=error.status_code, content=body, headers=headers)


@app.exception_handler(RequestValidationError)
def handle_validation_error(request: Request, error: RequestValidationError) -> JSONResponse:
    body = {
        "code": "BAD_REQUEST",
        "message": "Invalid request parameters or body.",
        "requestId": "request-" + uuid.uuid4().hex[:12],
    }
    return JSONResponse(status_code=400, content=body)


def get_caller(authorization: str | None = Header(default=None)) -> str:
    """The bearer token identifies the caller; bookings and keys are scoped to it."""
    tokens = os.environ.get("MOCK_PROVIDER_TOKENS", "travel-demo-token").split(",")
    if authorization is not None and authorization.startswith("Bearer "):
        token = authorization[len("Bearer "):].strip()
        if token in tokens:
            return token
    raise ProviderError(401, "UNAUTHORIZED", "The provider token is missing or invalid.")


# ---------- offer helpers ----------


def is_expired(offer: Offer) -> bool:
    return datetime.fromisoformat(offer.validUntil) <= now_utc()


def requote(record: OfferRecord, travelers: int) -> None:
    """Re-quote on party-size change or expiry; each change bumps the revision."""
    offer = record.offer
    changed = False
    if offer.travelers != travelers:
        offer.travelers = travelers
        offer.price.amount = money_text(record.price_per_traveler * travelers)
        changed = True
    if offer.available and is_expired(offer):
        offer.validUntil = to_utc_text(now_utc() + timedelta(minutes=REFRESH_MINUTES))
        changed = True
    if changed:
        record.revision_number += 1
        offer.revision = revision_text(offer.id, record.revision_number)


def fits_window(offer: Offer, request: SearchRequest) -> bool:
    starts_at = datetime.fromisoformat(offer.startsAt)
    ends_at = datetime.fromisoformat(offer.endsAt)
    # Destination-local dates: the end instant carries the destination offset.
    local_start = starts_at.astimezone(ends_at.tzinfo).date()
    return local_start >= request.startsOn and ends_at.date() <= request.endsOn


def matches(record: OfferRecord, provider_id: str, request: SearchRequest) -> bool:
    offer = record.offer
    if offer.providerId != provider_id or offer.category != request.category:
        return False
    if offer.destination.lower() != request.destination.lower():
        return False
    if request.category == "transport" and offer.origin.lower() != request.origin.lower():
        return False
    if not offer.available or record.max_travelers < request.travelers:
        return False
    return fits_window(offer, request)


# ---------- public contract ----------


@app.post("/v1/offers/search", response_model=SearchResponse, response_model_exclude_none=True)
def search_offers(request: SearchRequest, caller: str = Depends(get_caller)) -> SearchResponse:
    if request.startsOn > request.endsOn:
        raise ProviderError(400, "BAD_REQUEST", "startsOn must be on or before endsOn.")
    if request.category == "transport" and request.origin is None:
        raise ProviderError(400, "BAD_REQUEST", "origin is required for transport searches.")

    providers: list[str] = []
    if request.providerId is not None:
        if request.providerId not in SUPPLIERS:
            raise ProviderError(400, "BAD_REQUEST", "Unknown providerId.")
        providers.append(request.providerId)
    else:
        for provider_id, categories in SUPPLIERS.items():
            if request.category in categories:
                providers.append(provider_id)

    warning_codes = {
        "unavailable": "PROVIDER_UNAVAILABLE",
        "timeout": "PROVIDER_TIMEOUT",
        "rate_limited": "RATE_LIMITED",
    }
    offers: list[Offer] = []
    warnings: list[SupplierWarning] = []
    succeeded = 0
    with LOCK:
        for provider_id in providers:
            mode = FAULTS.supplier_modes.get(provider_id, "ok")
            if mode != "ok":
                warnings.append(SupplierWarning(
                    providerId=provider_id,
                    code=warning_codes[mode],
                    message="Supplier search failed: " + mode,
                ))
                continue
            succeeded += 1
            for record in OFFERS.values():
                if matches(record, provider_id, request):
                    requote(record, request.travelers)
                    offers.append(record.offer.model_copy(deep=True))

    if succeeded == 0:
        if len(providers) == 1 and warnings[0].code == "RATE_LIMITED":
            raise ProviderError(429, "RATE_LIMITED", "The provider rate limit was reached.", 2)
        raise ProviderError(
            503, "PROVIDER_UNAVAILABLE", "The requested provider operation is temporarily unavailable."
        )
    return SearchResponse(
        offers=offers,
        partial=len(warnings) > 0,
        warnings=warnings,
        searchedAt=to_utc_text(now_utc()),
    )


@app.get("/v1/offers/{offerId}", response_model=Offer, response_model_exclude_none=True)
def get_offer(offerId: str = Path(min_length=1, max_length=128), caller: str = Depends(get_caller)) -> Offer:
    with LOCK:
        record = OFFERS.get(offerId)
        if record is None:
            raise ProviderError(404, "NOT_FOUND", "Offer not found.")
        requote(record, record.offer.travelers)
        return record.offer.model_copy(deep=True)


def hash_request(request: CreateBookingRequest) -> str:
    # sort_keys: JSON property order must not make two bodies different.
    text = json.dumps(request.model_dump(), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@app.post("/v1/bookings", response_model=Booking, response_model_exclude_none=True, status_code=201)
def create_booking(
    request: CreateBookingRequest,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
    caller: str = Depends(get_caller),
) -> Booking:
    request_hash = hash_request(request)
    with LOCK:
        # Idempotency is resolved first, so a replay works even after the quote changed.
        saved = IDEMPOTENCY.get((caller, idempotency_key))
        if saved is not None:
            if saved.request_hash != request_hash:
                raise ProviderError(
                    409, "IDEMPOTENCY_CONFLICT", "This key was already used with a different request body."
                )
            response.status_code = 200
            return BOOKINGS[saved.booking_id].booking

        if (caller, request.clientReference) in REFERENCES:
            raise ProviderError(
                409, "REFERENCE_CONFLICT", "This client reference belongs to an existing booking request."
            )

        record = OFFERS.get(request.offerId)
        if record is None:
            raise ProviderError(404, "NOT_FOUND", "Offer not found.")
        offer = record.offer
        if (
            is_expired(offer)
            or offer.revision != request.expectedOfferRevision
            or offer.price.amount != request.expectedPrice.amount
        ):
            raise ProviderError(409, "OFFER_CHANGED", OFFER_CHANGED_MESSAGE)
        if not offer.available:
            raise ProviderError(409, "OFFER_UNAVAILABLE", "The offer is no longer available.")

        created_at = to_utc_text(now_utc())
        booking = Booking(
            id="booking-" + uuid.uuid4().hex[:12],
            clientReference=request.clientReference,
            offer=offer.model_copy(deep=True),
            status=FAULTS.booking_outcome,
            createdAt=created_at,
            updatedAt=created_at,
            failure=DECLINED if FAULTS.booking_outcome == "failed" else None,
        )
        BOOKINGS[booking.id] = BookingRecord(caller=caller, booking=booking)
        IDEMPOTENCY[(caller, idempotency_key)] = IdempotencyRecord(
            request_hash=request_hash, booking_id=booking.id
        )
        REFERENCES[(caller, request.clientReference)] = booking.id
        save_state()

        if FAULTS.drop_responses > 0:
            # Booking is committed; the caller just never sees the answer.
            FAULTS.drop_responses -= 1
            raise ProviderError(
                503, "PROVIDER_UNAVAILABLE", "The requested provider operation is temporarily unavailable."
            )
        return booking


@app.get(
    "/v1/bookings/by-reference/{clientReference}",
    response_model=Booking,
    response_model_exclude_none=True,
)
def get_booking_by_reference(
    clientReference: str = Path(min_length=1, max_length=128), caller: str = Depends(get_caller)
) -> Booking:
    with LOCK:
        booking_id = REFERENCES.get((caller, clientReference))
        if booking_id is None:
            raise ProviderError(404, "NOT_FOUND", "Booking not found.")
        return BOOKINGS[booking_id].booking


@app.get("/v1/bookings/{bookingId}", response_model=Booking, response_model_exclude_none=True)
def get_booking(
    bookingId: str = Path(min_length=1, max_length=128), caller: str = Depends(get_caller)
) -> Booking:
    with LOCK:
        record = BOOKINGS.get(bookingId)
        if record is None or record.caller != caller:
            raise ProviderError(404, "NOT_FOUND", "Booking not found.")
        return record.booking


# ---------- control interface (not part of the contract) ----------


@app.post("/control/reset")
def control_reset() -> dict[str, str]:
    with LOCK:
        reset_state()
        save_state()
    return {"status": "reset"}


@app.put("/control/suppliers/{providerId}/fault")
def control_supplier_fault(providerId: str, request: SupplierFaultRequest) -> dict[str, str]:
    if providerId not in SUPPLIERS:
        raise HTTPException(404, "Unknown supplier")
    FAULTS.supplier_modes[providerId] = request.mode
    return {"providerId": providerId, "mode": request.mode}


@app.put("/control/booking-outcome")
def control_booking_outcome(request: BookingOutcomeRequest) -> dict[str, str]:
    FAULTS.booking_outcome = request.outcome
    return {"outcome": request.outcome}


@app.put("/control/drop-booking-responses")
def control_drop_responses(request: DropResponsesRequest) -> dict[str, int]:
    FAULTS.drop_responses = request.count
    return {"count": request.count}


@app.put("/control/offers/{offerId}", response_model=Offer, response_model_exclude_none=True)
def control_offer(offerId: str, request: OfferControlRequest) -> Offer:
    with LOCK:
        record = OFFERS.get(offerId)
        if record is None:
            raise HTTPException(404, "Unknown offer")
        offer = record.offer
        changed = False
        if request.available is not None and request.available != offer.available:
            offer.available = request.available
            changed = True
        if request.pricePerTraveler is not None:
            record.price_per_traveler = Decimal(request.pricePerTraveler)
            offer.price.amount = money_text(record.price_per_traveler * offer.travelers)
            changed = True
        if changed:
            record.revision_number += 1
            offer.revision = revision_text(offer.id, record.revision_number)
        if request.expire:
            # Time-based expiry keeps the revision; the next quote refresh bumps it.
            offer.validUntil = to_utc_text(now_utc() - timedelta(minutes=1))
        return offer.model_copy(deep=True)


@app.post(
    "/control/bookings/{bookingId}/resolve", response_model=Booking, response_model_exclude_none=True
)
def control_resolve_booking(bookingId: str, request: ResolveBookingRequest) -> Booking:
    with LOCK:
        record = BOOKINGS.get(bookingId)
        if record is None:
            raise HTTPException(404, "Unknown booking")
        booking = record.booking
        if booking.status != "pending":
            raise HTTPException(409, "Only pending bookings can change outcome")
        booking.status = request.status
        booking.updatedAt = to_utc_text(now_utc())
        if request.status == "failed":
            booking.failure = DECLINED
        save_state()
        return booking
