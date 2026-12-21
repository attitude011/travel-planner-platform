import os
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

OFFER_ID = "offer-hotel-001"
REVISION = "quote-offer-hotel-001-v1"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("DOCS_DIR", str(tmp_path / "docs"))
    with TestClient(app) as test_client:
        yield test_client


def provider_offer() -> dict[str, Any]:
    return {
        "id": OFFER_ID,
        "providerId": "supplier-a",
        "category": "accommodation",
        "title": "Central hotel",
        "description": "One room.",
        "destination": "Lisbon",
        "startsAt": "2030-06-10T15:00:00+01:00",
        "endsAt": "2030-06-13T11:00:00+01:00",
        "travelers": 2,
        "price": {"amount": "420.00", "currency": "USD"},
        "revision": REVISION,
        "available": True,
        "validUntil": "2099-01-01T00:00:00Z",
        "restrictions": [],
    }


@pytest.fixture
def fake_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get_offer(offer_id: str) -> ProviderResponse:
        return ProviderResponse(status_code=200, body=provider_offer())

    def fake_create_booking(payload: dict[str, object], idempotency_key: str) -> ProviderResponse:
        reference = str(payload["clientReference"])
        body: dict[str, Any] = {
            "id": "pb-1",
            "clientReference": reference,
            "offer": provider_offer(),
            "status": "confirmed",
            "createdAt": "2030-01-01T00:00:00Z",
            "updatedAt": "2030-01-01T00:00:00Z",
        }
        return ProviderResponse(status_code=201, body=body)

    monkeypatch.setattr(provider, "get_offer", fake_get_offer)
    monkeypatch.setattr(provider, "create_booking", fake_create_booking)


def create_trip_with_booking(client: TestClient) -> str:
    body = {
        "title": "Lisbon long weekend",
        "destinations": ["Lisbon"],
        "start_date": "2030-06-10",
        "end_date": "2030-06-13",
        "budget_usd": "2000.00",
    }
    trip_id = str(client.post("/trips", json=body, headers=ORGANIZER).json()["id"])
    for headers, role in ((EDITOR, "editor"), (VIEWER, "viewer")):
        member = {"user_id": headers["X-User-Id"], "role": role}
        client.post("/trips/" + trip_id + "/members", json=member, headers=ORGANIZER)

    item = {
        "expected_version": 1,
        "offer_id": OFFER_ID,
        "category": "accommodation",
        "title": "Central hotel",
        "start_at": "2030-06-10T15:00:00+01:00",
        "end_at": "2030-06-13T11:00:00+01:00",
        "price_usd": "420.00",
        "offer_revision": REVISION,
        "valid_until": "2099-01-01T00:00:00Z",
        "supplier_id": "supplier-a",
    }
    added = client.post("/trips/" + trip_id + "/itinerary", json=item, headers=ORGANIZER)
    item_id = added.json()["itinerary"][0]["id"]
    booking = {
        "itinerary_item_id": item_id,
        "confirmed_terms": True,
        "expected_price_usd": "420.00",
        "expected_revision": REVISION,
    }
    booked = client.post("/trips/" + trip_id + "/bookings", json=booking, headers=ORGANIZER)
    assert booked.status_code == 201
    return trip_id


def generate(client: TestClient, trip_id: str) -> str:
    response = client.post("/trips/" + trip_id + "/documents", headers=ORGANIZER)
    assert response.status_code == 202
    assert response.json()["status"] == "waiting"
    return str(response.json()["id"])


def doc_url(trip_id: str, doc_id: str) -> str:
    return "/trips/" + trip_id + "/documents/" + doc_id


def test_roles_for_generate_retry_status_and_download(
    client: TestClient, fake_provider: None
) -> None:
    trip_id = create_trip_with_booking(client)
    for headers in (VIEWER, STRANGER):
        assert client.post("/trips/" + trip_id + "/documents", headers=headers).status_code == 403
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)

    for headers in (VIEWER, STRANGER):
        assert client.post(url + "/retry", headers=headers).status_code == 403
    assert client.get(url, headers=VIEWER).status_code == 200
    assert client.get(url + "/download", headers=VIEWER).status_code == 200
    assert client.get(url, headers=STRANGER).status_code == 403
    assert client.get(url + "/download", headers=STRANGER).status_code == 403
    assert client.get(doc_url(trip_id, "doc-missing"), headers=VIEWER).status_code == 404


def test_happy_path_generates_markdown(client: TestClient, fake_provider: None) -> None:
    trip_id = create_trip_with_booking(client)
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)

    status = client.get(url, headers=ORGANIZER).json()
    assert status["status"] == "complete"
    assert status["download_url"] == url + "/download"
    assert status["snapshot_version"] == 2

    download = client.get(url + "/download", headers=ORGANIZER)
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("text/markdown")
    text = download.text
    assert "# Lisbon long weekend" in text
    assert "Central hotel" in text
    assert "confirmed" in text
    assert "$420.00" in text
    assert "Remaining: $1580.00" in text

    detail = client.get("/trips/" + trip_id, headers=ORGANIZER).json()
    assert detail["documents"][0]["id"] == doc_id


def test_snapshot_is_not_changed_by_later_trip_edits(client: TestClient, fake_provider: None) -> None:
    trip_id = create_trip_with_booking(client)
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)
    before = client.get(url + "/download", headers=ORGANIZER).text

    patch = {"expected_version": 2, "title": "Renamed trip"}
    assert client.patch("/trips/" + trip_id, json=patch, headers=ORGANIZER).status_code == 200

    after = client.get(url + "/download", headers=ORGANIZER).text
    assert after == before
    assert "Renamed trip" not in after
    assert client.get(url, headers=ORGANIZER).json()["snapshot_version"] == 2


def test_missing_file_is_reported_as_failed(client: TestClient, fake_provider: None) -> None:
    trip_id = create_trip_with_booking(client)
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)
    os.remove(os.path.join(os.environ["DOCS_DIR"], doc_id + ".md"))

    status = client.get(url, headers=ORGANIZER).json()
    assert status["status"] == "failed"
    assert status["download_url"] is None
    assert status["error_message"] == "Document file is missing on disk"
    assert client.get(url + "/download", headers=ORGANIZER).status_code == 409


def test_download_of_missing_file_marks_failed(client: TestClient, fake_provider: None) -> None:
    trip_id = create_trip_with_booking(client)
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)
    os.remove(os.path.join(os.environ["DOCS_DIR"], doc_id + ".md"))

    assert client.get(url + "/download", headers=ORGANIZER).status_code == 409
    assert client.get(url, headers=ORGANIZER).json()["status"] == "failed"


def test_retry_only_failed_documents(client: TestClient, fake_provider: None) -> None:
    trip_id = create_trip_with_booking(client)
    doc_id = generate(client, trip_id)
    url = doc_url(trip_id, doc_id)

    assert client.post(url + "/retry", headers=ORGANIZER).status_code == 409

    os.remove(os.path.join(os.environ["DOCS_DIR"], doc_id + ".md"))
    assert client.get(url, headers=ORGANIZER).json()["status"] == "failed"

    retried = client.post(url + "/retry", headers=EDITOR)
    assert retried.status_code == 202
    assert retried.json()["status"] == "waiting"
    assert retried.json()["error_message"] is None

    status = client.get(url, headers=ORGANIZER).json()
    assert status["status"] == "complete"
    download = client.get(url + "/download", headers=ORGANIZER)
    assert download.status_code == 200
    assert "# Lisbon long weekend" in download.text
    assert not os.path.exists(os.path.join(os.environ["DOCS_DIR"], doc_id + ".md.tmp"))


def test_worker_failure_is_recorded(
    client: TestClient, fake_provider: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trip_id = create_trip_with_booking(client)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("DOCS_DIR", str(blocker))

    doc_id = generate(client, trip_id)
    status = client.get(doc_url(trip_id, doc_id), headers=ORGANIZER).json()
    assert status["status"] == "failed"
    assert status["error_message"] is not None
    assert client.get(doc_url(trip_id, doc_id) + "/download", headers=ORGANIZER).status_code == 409
