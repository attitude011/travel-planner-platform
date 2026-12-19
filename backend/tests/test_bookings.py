import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import provider
from backend.app.main import app
from backend.app.provider import ProviderResponse

ORGANIZER = {"X-User-Id": "olivia"}
EDITOR = {"X-User-Id": "eddie"}
VIEWER = {"X-User-Id": "vera"}
STRANGER = {"X-User-Id": "sam"}


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    path = str(tmp_path / "test.db")
    monkeypatch.setenv("DB_PATH", path)
    return path


@pytest.fixture
def client(db_path: str) -> Iterator[TestClient]:
    with TestClient(app) as test_client:
        yield test_client


class FakeProvider:
    """Scripted provider: each call returns the currently configured response."""

    def __init__(self) -> None:
        self.offer_response: ProviderResponse = ProviderResponse(
            status_code=200, body=provider_offer("offer-hotel-001", "420.00")
        )
        self.create_response: ProviderResponse = ProviderResponse(
            status_code=201, body={}
        )
        self.reference_response: ProviderResponse = ProviderResponse(
            status_code=404, body={"code": "NOT_FOUND", "message": "none"}
        )
        self.create_calls: list[dict[str, object]] = []
        self.create_keys: list[str] = []
        self.offer_calls: int = 0

    def get_offer(self, offer_id: str) -> ProviderResponse:
        self.offer_calls += 1
        return self.offer_response

    def create_booking(self, payload: dict[str, object], idempotency_key: str) -> ProviderResponse:
        self.create_calls.append(payload)
        self.create_keys.append(idempotency_key)
        if self.create_response.status_code in (200, 201):
            body = provider_booking(str(payload["clientReference"]), "confirmed")
            return ProviderResponse(status_code=self.create_response.status_code, body=body)
        return self.create_response

    def get_booking_by_reference(self, client_reference: str) -> ProviderResponse:
        if self.reference_response.status_code == 200:
            return ProviderResponse(
                status_code=200, body=provider_booking(client_reference, "confirmed")
            )
        return self.reference_response


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    instance = FakeProvider()
    monkeypatch.setattr(provider, "get_offer", instance.get_offer)
    monkeypatch.setattr(provider, "create_booking", instance.create_booking)
    monkeypatch.setattr(provider, "get_booking_by_reference", instance.get_booking_by_reference)
    return instance


def provider_offer(offer_id: str, amount: str) -> dict[str, Any]:
    return {
        "id": offer_id,
        "providerId": "supplier-a",
        "category": "accommodation",
        "title": "Central hotel",
        "description": "One room.",
        "destination": "Lisbon",
        "startsAt": "2030-06-10T15:00:00+01:00",
        "endsAt": "2030-06-13T11:00:00+01:00",
        "travelers": 2,
        "price": {"amount": amount, "currency": "USD"},
        "revision": "quote-" + offer_id + "-v1",
        "available": True,
        "validUntil": "2099-01-01T00:00:00Z",
        "restrictions": [],
    }


def provider_booking(client_reference: str, status: str) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "pb-" + client_reference,
        "clientReference": client_reference,
        "offer": provider_offer("offer-hotel-001", "420.00"),
        "status": status,
        "createdAt": "2030-01-01T00:00:00Z",
        "updatedAt": "2030-01-01T00:00:00Z",
    }
    return body


def create_trip(client: TestClient) -> str:
    body = {
        "title": "Lisbon",
        "destinations": ["Lisbon"],
        "start_date": "2030-06-10",
        "end_date": "2030-06-13",
        "budget_usd": "2000.00",
    }
    response = client.post("/trips", json=body, headers=ORGANIZER)
    assert response.status_code == 201
    trip_id = str(response.json()["id"])
    for headers, role in ((EDITOR, "editor"), (VIEWER, "viewer")):
        member = {"user_id": headers["X-User-Id"], "role": role}
        assert client.post("/trips/" + trip_id + "/members", json=member, headers=ORGANIZER).status_code == 200
    return trip_id


def add_item(
    client: TestClient,
    trip_id: str,
    version: int,
    offer_id: str = "offer-hotel-001",
    price: str = "420.00",
    valid_until: str = "2099-01-01T00:00:00Z",
) -> str:
    body = {
        "expected_version": version,
        "offer_id": offer_id,
        "category": "accommodation",
        "title": "Item " + offer_id,
        "start_at": "2030-06-10T15:00:00+01:00",
        "end_at": "2030-06-13T11:00:00+01:00",
        "price_usd": price,
        "offer_revision": "quote-" + offer_id + "-v1",
        "valid_until": valid_until,
        "supplier_id": "supplier-a",
    }
    response = client.post("/trips/" + trip_id + "/itinerary", json=body, headers=ORGANIZER)
    assert response.status_code == 201
    items = response.json()["itinerary"]
    for item in items:
        if item["offer_id"] == offer_id:
            return str(item["id"])
    raise AssertionError("item not found")


def book_body(item_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "itinerary_item_id": item_id,
        "confirmed_terms": True,
        "expected_price_usd": "420.00",
        "expected_revision": "quote-offer-hotel-001-v1",
    }
    body.update(overrides)
    return body


def book(client: TestClient, trip_id: str, body: dict[str, Any], headers: dict[str, str] = ORGANIZER) -> Any:
    return client.post("/trips/" + trip_id + "/bookings", json=body, headers=headers)


def booking_count(db_path: str) -> int:
    conn = sqlite3.connect(db_path)
    count = conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
    conn.close()
    return int(count)


def test_viewer_and_stranger_cannot_book_or_reconcile(client: TestClient, fake: FakeProvider) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)
    for headers in (VIEWER, STRANGER):
        assert book(client, trip_id, book_body(item_id), headers).status_code == 403
        url = "/trips/" + trip_id + "/bookings/b1/reconcile"
        assert client.post(url, headers=headers).status_code == 403
    assert fake.create_calls == []


def test_confirmed_terms_required_and_item_must_belong_to_trip(client: TestClient, fake: FakeProvider) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)
    assert book(client, trip_id, book_body(item_id, confirmed_terms=False)).status_code == 400
    assert book(client, trip_id, book_body("item-missing")).status_code == 404
    assert book(client, trip_id, book_body(item_id, expected_price_usd="abc")).status_code == 422
    assert fake.create_calls == []


def test_offer_changed_and_unavailable(client: TestClient, fake: FakeProvider, db_path: str) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)

    fake.offer_response = ProviderResponse(
        status_code=200, body=provider_offer("offer-hotel-001", "450.00")
    )
    changed_price = book(client, trip_id, book_body(item_id))
    assert changed_price.status_code == 409
    detail = changed_price.json()["detail"]
    assert detail["code"] == "OFFER_CHANGED"
    assert detail["latest_offer"]["price_usd"] == "450.00"

    fake.offer_response = ProviderResponse(
        status_code=200, body=provider_offer("offer-hotel-001", "420.00")
    )
    changed_revision = book(client, trip_id, book_body(item_id, expected_revision="old"))
    assert changed_revision.status_code == 409
    assert changed_revision.json()["detail"]["code"] == "OFFER_CHANGED"

    unavailable_offer = provider_offer("offer-hotel-001", "420.00")
    unavailable_offer["available"] = False
    fake.offer_response = ProviderResponse(status_code=200, body=unavailable_offer)
    unavailable = book(client, trip_id, book_body(item_id))
    assert unavailable.status_code == 409
    assert unavailable.json()["detail"]["code"] == "OFFER_UNAVAILABLE"

    expired_offer = provider_offer("offer-hotel-001", "420.00")
    expired_offer["validUntil"] = "2000-01-01T00:00:00Z"
    fake.offer_response = ProviderResponse(status_code=200, body=expired_offer)
    assert book(client, trip_id, book_body(item_id)).status_code == 409

    fake.offer_response = ProviderResponse(status_code=503, body={"code": "PROVIDER_UNAVAILABLE"})
    assert book(client, trip_id, book_body(item_id)).status_code == 503

    assert fake.create_calls == []
    assert booking_count(db_path) == 0


def test_confirmed_booking_locks_price_and_suppresses_expired_quote(
    client: TestClient, fake: FakeProvider
) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1, valid_until="2000-01-01T00:00:00Z")
    before = client.get("/trips/" + trip_id, headers=ORGANIZER).json()
    assert before["warnings"][0]["warning_type"] == "expired_quote"

    # The item's stored quote is stale, but the provider still offers the same terms.
    response = book(client, trip_id, book_body(item_id))
    assert response.status_code == 201
    booking = response.json()
    assert booking["status"] == "confirmed"
    assert booking["accepted_price_usd"] == "420.00"
    assert booking["provider_booking_id"] is not None
    assert fake.create_calls[0]["expectedPrice"] == {"amount": "420.00", "currency": "USD"}
    assert fake.create_keys[0] == booking["idempotency_key"]

    detail = client.get("/trips/" + trip_id, headers=EDITOR).json()
    assert detail["warnings"] == []
    assert detail["budget_summary"]["confirmed_usd"] == "420.00"
    assert detail["budget_summary"]["estimated_usd"] == "0.00"
    assert len(detail["bookings"]) == 1

    # A second booking for an item that is already confirmed is a conflict.
    assert book(client, trip_id, book_body(item_id)).status_code == 409


def test_provider_outage_leaves_unknown_then_reconcile_recovers(
    client: TestClient, fake: FakeProvider
) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)

    fake.create_response = ProviderResponse(
        status_code=0, body={"code": "PROVIDER_UNREACHABLE", "message": "timeout"}
    )
    response = book(client, trip_id, book_body(item_id))
    assert response.status_code == 202
    booking = response.json()
    assert booking["status"] == "unknown"
    assert "reconcile" in booking["next_step"]

    # Another new booking for the same item is blocked while the outcome is unknown.
    assert book(client, trip_id, book_body(item_id)).status_code == 409

    url = "/trips/" + trip_id + "/bookings/" + booking["id"] + "/reconcile"
    fake.reference_response = ProviderResponse(status_code=503, body={"code": "PROVIDER_UNAVAILABLE"})
    still_down = client.post(url, headers=EDITOR)
    assert still_down.status_code == 503
    detail = client.get("/trips/" + trip_id, headers=ORGANIZER).json()
    assert detail["bookings"][0]["status"] == "unknown"

    fake.reference_response = ProviderResponse(status_code=200, body={})
    recovered = client.post(url, headers=ORGANIZER)
    assert recovered.status_code == 200
    assert recovered.json()["status"] == "confirmed"
    assert recovered.json()["provider_booking_id"] is not None
    detail = client.get("/trips/" + trip_id, headers=ORGANIZER).json()
    assert detail["budget_summary"]["confirmed_usd"] == "420.00"


def test_provider_503_unknown_then_reconcile_404_fails(client: TestClient, fake: FakeProvider) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)
    fake.create_response = ProviderResponse(
        status_code=503, body={"code": "PROVIDER_UNAVAILABLE", "message": "down"}
    )
    booking = book(client, trip_id, book_body(item_id))
    assert booking.status_code == 202
    assert booking.json()["status"] == "unknown"

    url = "/trips/" + trip_id + "/bookings/" + booking.json()["id"] + "/reconcile"
    failed = client.post(url, headers=ORGANIZER)
    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_message"] == "No booking found at provider during reconciliation"

    assert client.post("/trips/" + trip_id + "/bookings/nope/reconcile", headers=ORGANIZER).status_code == 404


def test_idempotency_key_replays_without_duplicate_row(
    client: TestClient, fake: FakeProvider, db_path: str
) -> None:
    trip_id = create_trip(client)
    item_id = add_item(client, trip_id, 1)
    body = book_body(item_id, idempotency_key="my-key")

    fake.create_response = ProviderResponse(status_code=503, body={"message": "down"})
    first = book(client, trip_id, body)
    assert first.status_code == 202

    fake.create_response = ProviderResponse(status_code=201, body={})
    replay = book(client, trip_id, body)
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["client_reference"] == first.json()["client_reference"]
    assert replay.json()["status"] == "confirmed"
    assert fake.create_keys == ["my-key", "my-key"]
    assert fake.create_calls[0]["clientReference"] == fake.create_calls[1]["clientReference"]

    # Replaying a confirmed booking never reaches the provider again.
    again = book(client, trip_id, body)
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert len(fake.create_calls) == 2
    assert booking_count(db_path) == 1


def test_partial_outcome_confirmed_and_failed(client: TestClient, fake: FakeProvider) -> None:
    trip_id = create_trip(client)
    first_id = add_item(client, trip_id, 1)
    second_id = add_item(client, trip_id, 2, offer_id="offer-tour-001", price="80.00")

    assert book(client, trip_id, book_body(first_id)).status_code == 201

    fake.offer_response = ProviderResponse(
        status_code=200, body=provider_offer("offer-tour-001", "80.00")
    )
    fake.create_response = ProviderResponse(
        status_code=409, body={"code": "OFFER_UNAVAILABLE", "message": "Sold out"}
    )
    second = book(
        client,
        trip_id,
        book_body(second_id, expected_price_usd="80.00", expected_revision="quote-offer-tour-001-v1"),
    )
    assert second.status_code == 201
    assert second.json()["status"] == "failed"
    assert second.json()["error_message"] == "Sold out"

    detail = client.get("/trips/" + trip_id, headers=VIEWER).json()
    statuses: list[str] = []
    for booking in detail["bookings"]:
        statuses.append(booking["status"])
    assert sorted(statuses) == ["confirmed", "failed"]
    assert detail["budget_summary"]["confirmed_usd"] == "420.00"
    assert detail["budget_summary"]["estimated_usd"] == "80.00"
