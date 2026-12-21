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


def trip_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Lisbon long weekend",
        "destinations": ["Lisbon"],
        "start_date": "2030-06-10",
        "end_date": "2030-06-13",
        "budget_usd": "2000.00",
    }
    body.update(overrides)
    return body


def item_body(version: int, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "expected_version": version,
        "offer_id": "offer-hotel-001",
        "category": "accommodation",
        "title": "Central hotel",
        "start_at": "2030-06-10T15:00:00+01:00",
        "end_at": "2030-06-13T11:00:00+01:00",
        "price_usd": "420.00",
        "offer_revision": "quote-offer-hotel-001-v1",
        "valid_until": "2099-01-01T00:00:00Z",
        "supplier_id": "supplier-a",
    }
    body.update(overrides)
    return body


def create_trip(client: TestClient, **overrides: Any) -> dict[str, Any]:
    response = client.post("/trips", json=trip_body(**overrides), headers=ORGANIZER)
    assert response.status_code == 201
    return response.json()


def add_member(client: TestClient, trip_id: str, headers: dict[str, str], role: str) -> None:
    body = {"user_id": headers["X-User-Id"], "role": role}
    response = client.post("/trips/" + trip_id + "/members", json=body, headers=ORGANIZER)
    assert response.status_code == 200


# ---------- auth, trips, roles ----------


def test_health_and_missing_user(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/trips").status_code == 401
    assert client.get("/trips", headers={"X-User-Id": "  "}).status_code == 401


def test_create_trip_validation(client: TestClient) -> None:
    bad_bodies = [
        trip_body(destinations=[]),
        trip_body(destinations=["  "]),
        trip_body(start_date="2030-06-14", end_date="2030-06-10"),
        trip_body(budget_usd="-1"),
        trip_body(budget_usd="abc"),
        trip_body(budget_usd="NaN"),
    ]
    for body in bad_bodies:
        response = client.post("/trips", json=body, headers=ORGANIZER)
        assert response.status_code == 422, body


def test_create_list_and_read_trip(client: TestClient) -> None:
    trip = create_trip(client)
    assert trip["version"] == 1
    assert trip["your_role"] == "organizer"
    assert trip["members"] == [{"user_id": "olivia", "role": "organizer"}]
    assert trip["budget_summary"]["remaining_usd"] == "2000.00"

    listed = client.get("/trips", headers=ORGANIZER).json()
    assert len(listed) == 1 and listed[0]["id"] == trip["id"]
    assert client.get("/trips", headers=STRANGER).json() == []


def test_role_checks(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    add_member(client, trip_id, EDITOR, "editor")
    add_member(client, trip_id, VIEWER, "viewer")

    assert client.get("/trips/trip-missing", headers=ORGANIZER).status_code == 404
    assert client.get("/trips/" + trip_id, headers=STRANGER).status_code == 403
    assert client.get("/trips/" + trip_id, headers=VIEWER).status_code == 200

    patch = {"expected_version": 1, "title": "New title"}
    assert client.patch("/trips/" + trip_id, json=patch, headers=VIEWER).status_code == 403
    assert client.patch("/trips/" + trip_id, json=patch, headers=EDITOR).status_code == 200

    member = {"user_id": "zed", "role": "viewer"}
    assert client.post("/trips/" + trip_id + "/members", json=member, headers=EDITOR).status_code == 403
    assert client.post("/trips/" + trip_id + "/members", json=member, headers=STRANGER).status_code == 403
    add_itinerary = client.post(
        "/trips/" + trip_id + "/itinerary", json=item_body(2), headers=VIEWER
    )
    assert add_itinerary.status_code == 403


def test_member_role_can_change_but_not_organizer(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    add_member(client, trip_id, EDITOR, "viewer")
    add_member(client, trip_id, EDITOR, "editor")
    detail = client.get("/trips/" + trip_id, headers=ORGANIZER).json()
    roles = {}
    for member in detail["members"]:
        roles[member["user_id"]] = member["role"]
    assert roles == {"olivia": "organizer", "eddie": "editor"}

    demote = {"user_id": "olivia", "role": "viewer"}
    response = client.post("/trips/" + trip_id + "/members", json=demote, headers=ORGANIZER)
    assert response.status_code == 409


# ---------- optimistic locking ----------


def test_patch_trip_uses_optimistic_lock(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    first = client.patch(
        "/trips/" + trip_id, json={"expected_version": 1, "title": "A"}, headers=ORGANIZER
    )
    assert first.status_code == 200
    assert first.json()["version"] == 2

    stale = client.patch(
        "/trips/" + trip_id, json={"expected_version": 1, "title": "B"}, headers=ORGANIZER
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_version"] == 2
    assert client.get("/trips/" + trip_id, headers=ORGANIZER).json()["title"] == "A"


def test_patch_validates_merged_dates(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    patch = {"expected_version": 1, "start_date": "2030-07-01"}
    response = client.patch("/trips/" + trip_id, json=patch, headers=ORGANIZER)
    assert response.status_code == 422
    assert client.get("/trips/" + trip_id, headers=ORGANIZER).json()["version"] == 1


def test_itinerary_add_and_delete_bump_version(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    added = client.post("/trips/" + trip_id + "/itinerary", json=item_body(1), headers=ORGANIZER)
    assert added.status_code == 201
    assert added.json()["version"] == 2
    item_id = added.json()["itinerary"][0]["id"]

    stale_add = client.post("/trips/" + trip_id + "/itinerary", json=item_body(1), headers=ORGANIZER)
    assert stale_add.status_code == 409
    assert stale_add.json()["detail"]["current_version"] == 2

    url = "/trips/" + trip_id + "/itinerary/" + item_id
    stale_delete = client.delete(url + "?expected_version=1", headers=ORGANIZER)
    assert stale_delete.status_code == 409
    assert len(client.get("/trips/" + trip_id, headers=ORGANIZER).json()["itinerary"]) == 1

    deleted = client.delete(url + "?expected_version=2", headers=ORGANIZER)
    assert deleted.status_code == 200
    assert deleted.json()["version"] == 3
    assert deleted.json()["itinerary"] == []
    assert client.delete(url + "?expected_version=3", headers=ORGANIZER).status_code == 404


def test_itinerary_input_validation(client: TestClient) -> None:
    trip_id = create_trip(client)["id"]
    bad_bodies = [
        item_body(1, end_at="2030-06-10T15:00:00+01:00"),
        item_body(1, start_at="2030-06-10T15:00:00"),
        item_body(1, price_usd="-5.00"),
        item_body(1, valid_until="tomorrow"),
    ]
    for body in bad_bodies:
        response = client.post("/trips/" + trip_id + "/itinerary", json=body, headers=ORGANIZER)
        assert response.status_code == 422, body
    assert client.get("/trips/" + trip_id, headers=ORGANIZER).json()["version"] == 1


def test_item_with_live_booking_cannot_be_deleted(client: TestClient, db_path: str) -> None:
    trip_id = create_trip(client)["id"]
    added = client.post("/trips/" + trip_id + "/itinerary", json=item_body(1), headers=ORGANIZER)
    item_id = added.json()["itinerary"][0]["id"]

    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO bookings (id, trip_id, itinerary_item_id, offer_id, client_reference, "
        "idempotency_key, status, accepted_price_usd, accepted_revision, updated_at) "
        "VALUES ('b1', ?, ?, 'offer-hotel-001', 'ref-1', 'key-1', 'confirmed', '420.00', 'v1', 'now')",
        (trip_id, item_id),
    )
    conn.commit()
    conn.close()

    url = "/trips/" + trip_id + "/itinerary/" + item_id + "?expected_version=2"
    assert client.delete(url, headers=ORGANIZER).status_code == 409

    # The confirmed booking counts as confirmed spend, not as an estimate.
    budget = client.get("/trips/" + trip_id, headers=ORGANIZER).json()["budget_summary"]
    assert budget["confirmed_usd"] == "420.00"
    assert budget["estimated_usd"] == "0.00"


# ---------- warnings and budget ----------


def test_warnings_and_budget_rounding(client: TestClient) -> None:
    trip_id = create_trip(client, budget_usd="500.00")["id"]
    first = item_body(1, title="Hotel", price_usd="10.005")
    second = item_body(
        2,
        title="Tour",
        offer_id="offer-activity-001",
        start_at="2030-06-11T10:00:00+01:00",
        end_at="2030-06-11T13:00:00+01:00",
        price_usd="99.994",
        valid_until="2000-01-01T00:00:00Z",
    )
    touching = item_body(
        3,
        title="Dinner",
        offer_id="offer-activity-002",
        start_at="2030-06-11T13:00:00+01:00",
        end_at="2030-06-11T15:00:00+01:00",
        price_usd="0.00",
    )
    client.post("/trips/" + trip_id + "/itinerary", json=first, headers=ORGANIZER)
    client.post("/trips/" + trip_id + "/itinerary", json=second, headers=ORGANIZER)
    detail = client.post("/trips/" + trip_id + "/itinerary", json=touching, headers=ORGANIZER).json()

    kinds = []
    for warning in detail["warnings"]:
        kinds.append(warning["warning_type"])
    # The tour sits inside the hotel stay and its quote is expired; the dinner only touches it.
    assert sorted(kinds) == ["expired_quote", "overlap", "overlap"]
    assert detail["scheduling_rules_note"] != ""

    budget = detail["budget_summary"]
    assert budget["estimated_usd"] == "110.00"
    assert budget["confirmed_usd"] == "0.00"
    assert budget["total_planned_usd"] == "110.00"
    assert budget["remaining_usd"] == "390.00"


def test_item_price_is_party_total_and_never_multiplied(client: TestClient) -> None:
    trip_id = create_trip(client, budget_usd="1000.00")["id"]
    # 420.00 is the provider's total for a 3-night stay for 2 travelers.
    detail = client.post(
        "/trips/" + trip_id + "/itinerary", json=item_body(1, price_usd="420.00"), headers=ORGANIZER
    ).json()
    assert detail["itinerary"][0]["price_usd"] == "420.00"
    assert detail["budget_summary"]["estimated_usd"] == "420.00"
    assert detail["budget_summary"]["remaining_usd"] == "580.00"


# ---------- search proxy ----------


def provider_offer() -> dict[str, Any]:
    return {
        "id": "offer-hotel-001",
        "providerId": "supplier-a",
        "category": "accommodation",
        "title": "Central hotel",
        "description": "One room.",
        "destination": "Lisbon",
        "startsAt": "2030-06-10T15:00:00+01:00",
        "endsAt": "2030-06-13T11:00:00+01:00",
        "travelers": 2,
        "price": {"amount": "420.00", "currency": "USD"},
        "revision": "quote-offer-hotel-001-v1",
        "available": True,
        "validUntil": "2099-01-01T00:00:00Z",
        "restrictions": ["Non-refundable simulated booking"],
    }


def search_body() -> dict[str, Any]:
    return {
        "category": "accommodation",
        "destination": "Lisbon",
        "startsOn": "2030-06-10",
        "endsOn": "2030-06-13",
        "travelers": 2,
    }


def fake_provider(
    monkeypatch: pytest.MonkeyPatch, status_code: int, body: dict[str, object]
) -> list[dict[str, object]]:
    received: list[dict[str, object]] = []

    def fake_search(payload: dict[str, object]) -> ProviderResponse:
        received.append(payload)
        return ProviderResponse(status_code=status_code, body=body)

    monkeypatch.setattr(provider, "search_offers", fake_search)
    return received


def test_search_complete_maps_offers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    trip_id = create_trip(client)["id"]
    body: dict[str, object] = {
        "offers": [provider_offer()],
        "partial": False,
        "warnings": [],
        "searchedAt": "2030-01-01T00:00:00Z",
    }
    received = fake_provider(monkeypatch, 200, body)

    response = client.post(
        "/trips/" + trip_id + "/offers/search", json=search_body(), headers=ORGANIZER
    )
    assert response.status_code == 200
    result = response.json()
    assert result["search_status"] == "complete"
    assert result["offers"][0]["offer_id"] == "offer-hotel-001"
    assert result["offers"][0]["price_usd"] == "420.00"
    assert result["searched_at"] == "2030-01-01T00:00:00Z"
    assert "unconfirmed" in result["price_notice"]
    assert received[0]["startsOn"] == "2030-06-10"
    assert "origin" not in received[0]


def test_search_partial_empty_and_failed(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    trip_id = create_trip(client)["id"]
    url = "/trips/" + trip_id + "/offers/search"
    warning = {"providerId": "supplier-a", "code": "PROVIDER_TIMEOUT", "message": "slow"}

    partial_body: dict[str, object] = {
        "offers": [provider_offer()],
        "partial": True,
        "warnings": [warning],
        "searchedAt": "2030-01-01T00:00:00Z",
    }
    fake_provider(monkeypatch, 200, partial_body)
    partial = client.post(url, json=search_body(), headers=ORGANIZER).json()
    assert partial["search_status"] == "partial"
    assert partial["warnings"][0]["provider_id"] == "supplier-a"
    assert len(partial["offers"]) == 1

    empty_body: dict[str, object] = {
        "offers": [],
        "partial": False,
        "warnings": [],
        "searchedAt": "2030-01-01T00:00:00Z",
    }
    fake_provider(monkeypatch, 200, empty_body)
    assert client.post(url, json=search_body(), headers=ORGANIZER).json()["search_status"] == "empty"

    unreachable: dict[str, object] = {"code": "PROVIDER_UNREACHABLE", "message": "boom"}
    fake_provider(monkeypatch, 0, unreachable)
    failed = client.post(url, json=search_body(), headers=ORGANIZER)
    assert failed.status_code == 200
    assert failed.json()["search_status"] == "failed"
    assert failed.json()["offers"] == []
    assert failed.json()["warnings"][0]["code"] == "PROVIDER_UNREACHABLE"

    unavailable: dict[str, object] = {"code": "PROVIDER_UNAVAILABLE", "message": "down"}
    fake_provider(monkeypatch, 503, unavailable)
    assert client.post(url, json=search_body(), headers=ORGANIZER).json()["search_status"] == "failed"


def test_search_provider_bad_request_and_access(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    trip_id = create_trip(client)["id"]
    url = "/trips/" + trip_id + "/offers/search"
    bad: dict[str, object] = {"code": "BAD_REQUEST", "message": "Unknown providerId."}
    fake_provider(monkeypatch, 400, bad)
    response = client.post(url, json=search_body(), headers=ORGANIZER)
    assert response.status_code == 400

    assert client.post(url, json=search_body(), headers=STRANGER).status_code == 403
    assert client.post(url, json=search_body()).status_code == 401
    wrong = search_body()
    wrong["travelers"] = 0
    assert client.post(url, json=wrong, headers=ORGANIZER).status_code == 422
