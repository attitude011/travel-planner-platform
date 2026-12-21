from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.data import BOOKINGS, IDEMPOTENCY, REFERENCES, load_state, reset_state
from app.main import app

AUTH = {"Authorization": "Bearer travel-demo-token"}
OTHER_AUTH = {"Authorization": "Bearer other-token"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("MOCK_PROVIDER_TOKENS", "travel-demo-token,other-token")
    reset_state()
    return TestClient(app)


def lisbon_search(category: str = "accommodation", **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "category": category,
        "destination": "Lisbon",
        "startsOn": "2030-06-10",
        "endsOn": "2030-06-13",
        "travelers": 2,
    }
    if category == "transport":
        body["origin"] = "London"
    body.update(overrides)
    return body


def booking_body(offer: dict[str, Any], reference: str = "trip-42-hotel-1") -> dict[str, Any]:
    return {
        "clientReference": reference,
        "offerId": offer["id"],
        "expectedOfferRevision": offer["revision"],
        "expectedPrice": offer["price"],
    }


def key(value: str = "key-1", headers: dict[str, str] = AUTH) -> dict[str, str]:
    return {**headers, "Idempotency-Key": value}


def get_hotel(client: TestClient) -> dict[str, Any]:
    return client.get("/v1/offers/offer-hotel-001", headers=AUTH).json()


def offer_ids(response_json: dict[str, Any]) -> list[str]:
    ids = []
    for offer in response_json["offers"]:
        ids.append(offer["id"])
    return ids


# ---------- search and offers ----------


def test_requires_token(client: TestClient) -> None:
    response = client.post("/v1/offers/search", json=lisbon_search())
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHORIZED"
    wrong = client.get("/v1/offers/offer-hotel-001", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401


def test_search_accommodation_respects_date_window(client: TestClient) -> None:
    response = client.post("/v1/offers/search", json=lisbon_search(), headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["partial"] is False and body["warnings"] == []
    # offer-hotel-003 is a seven-night stay and does not fit 10-13 June.
    assert offer_ids(body) == ["offer-hotel-001", "offer-hotel-002"]


def test_price_is_total_for_party(client: TestClient) -> None:
    two = client.post("/v1/offers/search", json=lisbon_search(), headers=AUTH).json()
    four = client.post("/v1/offers/search", json=lisbon_search(travelers=4), headers=AUTH).json()
    assert two["offers"][0]["price"] == {"amount": "420.00", "currency": "USD"}
    assert four["offers"][0]["price"]["amount"] == "840.00"
    assert four["offers"][0]["revision"] != two["offers"][0]["revision"]


def test_transport_matching_is_case_insensitive(client: TestClient) -> None:
    body = lisbon_search("transport", destination="LISBON", origin="london")
    response = client.post("/v1/offers/search", json=body, headers=AUTH)
    assert offer_ids(response.json()) == ["offer-transport-001", "offer-transport-002"]


def test_no_matches_is_complete_and_empty(client: TestClient) -> None:
    unknown = client.post("/v1/offers/search", json=lisbon_search(destination="Atlantis"), headers=AUTH)
    assert unknown.status_code == 200
    assert unknown.json() == {**unknown.json(), "offers": [], "partial": False}
    too_big = client.post("/v1/offers/search", json=lisbon_search(travelers=20), headers=AUTH)
    assert too_big.json()["offers"] == []


def test_search_bad_requests(client: TestClient) -> None:
    no_origin = lisbon_search("transport")
    del no_origin["origin"]
    bodies = [
        no_origin,
        lisbon_search(startsOn="2030-06-14", endsOn="2030-06-10"),
        lisbon_search(providerId="supplier-zzz"),
        lisbon_search(travelers=21),
        lisbon_search(color="blue"),
    ]
    for body in bodies:
        response = client.post("/v1/offers/search", json=body, headers=AUTH)
        assert response.status_code == 400, body
        assert response.json()["code"] == "BAD_REQUEST"


def test_partial_results_when_one_supplier_fails(client: TestClient) -> None:
    client.put("/control/suppliers/supplier-a/fault", json={"mode": "timeout"})
    body = client.post("/v1/offers/search", json=lisbon_search(), headers=AUTH).json()
    assert body["partial"] is True
    assert body["warnings"][0]["providerId"] == "supplier-a"
    assert body["warnings"][0]["code"] == "PROVIDER_TIMEOUT"
    assert offer_ids(body) == ["offer-hotel-002"]


def test_all_suppliers_failing_is_503(client: TestClient) -> None:
    client.put("/control/suppliers/supplier-a/fault", json={"mode": "unavailable"})
    client.put("/control/suppliers/supplier-c/fault", json={"mode": "unavailable"})
    response = client.post("/v1/offers/search", json=lisbon_search(), headers=AUTH)
    assert response.status_code == 503
    assert response.json()["code"] == "PROVIDER_UNAVAILABLE"


def test_single_rate_limited_supplier_is_429(client: TestClient) -> None:
    client.put("/control/suppliers/supplier-a/fault", json={"mode": "rate_limited"})
    response = client.post("/v1/offers/search", json=lisbon_search(providerId="supplier-a"), headers=AUTH)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) >= 1


def test_get_offer_states(client: TestClient) -> None:
    assert get_hotel(client)["price"]["amount"] == "420.00"
    missing = client.get("/v1/offers/offer-nope", headers=AUTH)
    assert missing.status_code == 404 and missing.json()["code"] == "NOT_FOUND"

    client.put("/control/offers/offer-hotel-001", json={"available": False})
    assert get_hotel(client)["available"] is False
    search = client.post("/v1/offers/search", json=lisbon_search(), headers=AUTH).json()
    assert "offer-hotel-001" not in offer_ids(search)


def test_expired_quote_is_refreshed_with_new_revision(client: TestClient) -> None:
    before = get_hotel(client)
    client.put("/control/offers/offer-hotel-001", json={"expire": True})
    after = get_hotel(client)
    assert after["revision"] != before["revision"]
    assert after["validUntil"] != before["validUntil"]


# ---------- bookings ----------


def test_create_and_read_booking(client: TestClient) -> None:
    offer = get_hotel(client)
    response = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert response.status_code == 201
    booking = response.json()
    assert booking["status"] == "confirmed"
    assert booking["offer"]["price"]["amount"] == "420.00"
    assert "failure" not in booking
    assert client.get("/v1/bookings/" + booking["id"], headers=AUTH).json() == booking
    by_reference = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH)
    assert by_reference.json() == booking


def test_booking_input_validation_and_auth(client: TestClient) -> None:
    offer = get_hotel(client)
    assert client.post("/v1/bookings", json=booking_body(offer), headers={"Idempotency-Key": "k"}).status_code == 401
    assert client.post("/v1/bookings", json=booking_body(offer), headers=AUTH).status_code == 400
    bad_price = booking_body(offer)
    bad_price["expectedPrice"] = {"amount": "420", "currency": "USD"}
    assert client.post("/v1/bookings", json=bad_price, headers=key()).status_code == 400


def test_idempotent_replay_returns_200(client: TestClient) -> None:
    offer = get_hotel(client)
    body = booking_body(offer)
    first = client.post("/v1/bookings", json=body, headers=key())
    reordered = {
        "expectedPrice": {"currency": "USD", "amount": body["expectedPrice"]["amount"]},
        "expectedOfferRevision": body["expectedOfferRevision"],
        "offerId": body["offerId"],
        "clientReference": body["clientReference"],
    }
    replay = client.post("/v1/bookings", json=reordered, headers=key())
    assert replay.status_code == 200
    assert replay.json() == first.json()


def test_replay_works_after_quote_changed(client: TestClient) -> None:
    offer = get_hotel(client)
    first = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    client.put("/control/offers/offer-hotel-001", json={"expire": True, "pricePerTraveler": "999.00"})
    replay = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]
    assert replay.json()["offer"]["price"]["amount"] == "420.00"


def test_conflicts_for_key_and_reference(client: TestClient) -> None:
    offer = get_hotel(client)
    client.post("/v1/bookings", json=booking_body(offer), headers=key("key-1"))

    other_offer = client.get("/v1/offers/offer-hotel-002", headers=AUTH).json()
    different = client.post("/v1/bookings", json=booking_body(other_offer), headers=key("key-1"))
    assert different.status_code == 409
    assert different.json()["code"] == "IDEMPOTENCY_CONFLICT"

    same_reference = client.post("/v1/bookings", json=booking_body(offer), headers=key("key-2"))
    assert same_reference.status_code == 409
    assert same_reference.json()["code"] == "REFERENCE_CONFLICT"


def test_offer_changed_rejections_create_nothing(client: TestClient) -> None:
    offer = get_hotel(client)

    stale = booking_body(offer)
    stale["expectedOfferRevision"] = "quote-offer-hotel-001-v0"
    wrong_price = booking_body(offer)
    wrong_price["expectedPrice"] = {"amount": "1.00", "currency": "USD"}
    for index, body in enumerate([stale, wrong_price]):
        response = client.post("/v1/bookings", json=body, headers=key("k" + str(index)))
        assert response.status_code == 409
        assert response.json()["code"] == "OFFER_CHANGED"

    client.put("/control/offers/offer-hotel-001", json={"expire": True})
    expired = client.post("/v1/bookings", json=booking_body(offer), headers=key("k3"))
    assert expired.json()["code"] == "OFFER_CHANGED"

    lookup = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH)
    assert lookup.status_code == 404


def test_unavailable_and_unknown_offers(client: TestClient) -> None:
    client.put("/control/offers/offer-hotel-001", json={"available": False})
    offer = get_hotel(client)
    unavailable = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert unavailable.status_code == 409
    assert unavailable.json()["code"] == "OFFER_UNAVAILABLE"

    body = booking_body(offer)
    body["offerId"] = "offer-nope"
    assert client.post("/v1/bookings", json=body, headers=key("k2")).status_code == 404


def test_bookings_are_scoped_to_caller(client: TestClient) -> None:
    offer = get_hotel(client)
    mine = client.post("/v1/bookings", json=booking_body(offer), headers=key()).json()
    assert client.get("/v1/bookings/" + mine["id"], headers=OTHER_AUTH).status_code == 404
    other_lookup = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=OTHER_AUTH)
    assert other_lookup.status_code == 404

    theirs = client.post("/v1/bookings", json=booking_body(offer), headers=key("key-1", OTHER_AUTH))
    assert theirs.status_code == 201
    assert theirs.json()["id"] != mine["id"]


def test_pending_booking_resolves_once(client: TestClient) -> None:
    client.put("/control/booking-outcome", json={"outcome": "pending"})
    offer = get_hotel(client)
    created = client.post("/v1/bookings", json=booking_body(offer), headers=key()).json()
    assert created["status"] == "pending"

    client.post("/control/bookings/" + created["id"] + "/resolve", json={"status": "failed"})
    current = client.get("/v1/bookings/" + created["id"], headers=AUTH).json()
    assert current["status"] == "failed"
    assert current["failure"]["code"] == "SUPPLIER_DECLINED"
    assert current["offer"] == created["offer"]
    assert current["createdAt"] == created["createdAt"]

    again = client.post("/control/bookings/" + created["id"] + "/resolve", json={"status": "confirmed"})
    assert again.status_code == 409
    replay = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert replay.status_code == 200 and replay.json()["status"] == "failed"


def test_lost_response_leaves_accepted_booking(client: TestClient) -> None:
    offer = get_hotel(client)
    client.put("/control/drop-booking-responses", json={"count": 1})
    lost = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert lost.status_code == 503

    found = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH)
    assert found.status_code == 200
    retry = client.post("/v1/bookings", json=booking_body(offer), headers=key())
    assert retry.status_code == 200
    assert retry.json()["id"] == found.json()["id"]


def test_reset_clears_bookings(client: TestClient) -> None:
    client.post("/v1/bookings", json=booking_body(get_hotel(client)), headers=key())
    client.post("/control/reset")
    lookup = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH)
    assert lookup.status_code == 404


def test_bookings_survive_restart(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOCK_STATE_FILE", str(tmp_path / "state.json"))
    offer = get_hotel(client)
    created = client.post("/v1/bookings", json=booking_body(offer), headers=key("restart-key"))
    assert created.status_code == 201

    # A restart drops memory and re-imports state from the file.
    BOOKINGS.clear()
    IDEMPOTENCY.clear()
    REFERENCES.clear()
    load_state()

    found = client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH)
    assert found.status_code == 200 and found.json()["id"] == created.json()["id"]
    replay = client.post("/v1/bookings", json=booking_body(offer), headers=key("restart-key"))
    assert replay.status_code == 200 and replay.json()["id"] == created.json()["id"]
    other = client.post("/v1/bookings", json=booking_body(offer), headers=key("another-key"))
    assert other.status_code == 409 and other.json()["code"] == "REFERENCE_CONFLICT"

    client.post("/control/reset")
    BOOKINGS.clear()
    load_state()
    assert client.get("/v1/bookings/by-reference/trip-42-hotel-1", headers=AUTH).status_code == 404
