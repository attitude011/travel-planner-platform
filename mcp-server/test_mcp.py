import asyncio
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server

REAL_CLIENT = httpx.Client
EXPECTED_TOOLS = ["get_trip_details", "list_user_trips", "search_trip_offers"]


def _install_transport(
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    body: object,
    seen: list[httpx.Request],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status_code, json=body)

    def make_client(timeout: float) -> httpx.Client:
        return REAL_CLIENT(timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server.httpx, "Client", make_client)


def test_registers_only_read_only_tools() -> None:
    tools = asyncio.run(server.mcp.list_tools())
    names: list[str] = []
    for tool in tools:
        names.append(tool.name)
    assert sorted(names) == EXPECTED_TOOLS


def test_list_user_trips_forwards_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 200, [{"id": "t1"}], seen)
    result = server.list_user_trips("alice")
    assert result == {"ok": True, "status_code": 200, "data": [{"id": "t1"}]}
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/trips"
    assert seen[0].headers["X-User-Id"] == "alice"


def test_get_trip_details(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 200, {"id": "t1"}, seen)
    result = server.get_trip_details("alice", "t1")
    assert result["ok"] is True
    assert seen[0].url.path == "/trips/t1"
    assert seen[0].headers["X-User-Id"] == "alice"


def test_search_trip_offers_maps_camel_case(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 200, {"offers": []}, seen)
    result = server.search_trip_offers(
        "alice", "t1", "flight", "LIS", "2026-05-01", "2026-05-08", 2, origin="JFK"
    )
    assert result["ok"] is True
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/trips/t1/offers/search"
    assert seen[0].headers["X-User-Id"] == "alice"
    assert json.loads(seen[0].content) == {
        "category": "flight",
        "destination": "LIS",
        "startsOn": "2026-05-01",
        "endsOn": "2026-05-08",
        "travelers": 2,
        "origin": "JFK",
    }


def test_search_trip_offers_omits_none_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 200, {"offers": []}, seen)
    server.search_trip_offers("alice", "t1", "hotel", "LIS", "2026-05-01", "2026-05-08", 1)
    payload = json.loads(seen[0].content)
    assert "origin" not in payload
    assert "providerId" not in payload


def test_search_trip_offers_includes_provider_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 200, {"offers": []}, seen)
    server.search_trip_offers(
        "alice", "t1", "hotel", "LIS", "2026-05-01", "2026-05-08", 1, provider_id="p1"
    )
    assert json.loads(seen[0].content)["providerId"] == "p1"


def test_forbidden_returns_ok_false(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    _install_transport(monkeypatch, 403, {"detail": "forbidden"}, seen)
    result = server.get_trip_details("mallory", "t1")
    assert result["ok"] is False
    assert result["status_code"] == 403
    assert "forbidden" in str(result["error"])


def test_unreachable_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def make_client(timeout: float) -> httpx.Client:
        return REAL_CLIENT(timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server.httpx, "Client", make_client)
    result = server.list_user_trips("alice")
    assert result["ok"] is False
    assert result["status_code"] == 0


def test_invalid_json_response(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    def make_client(timeout: float) -> httpx.Client:
        return REAL_CLIENT(timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(server.httpx, "Client", make_client)
    result = server.list_user_trips("alice")
    assert result["ok"] is False
