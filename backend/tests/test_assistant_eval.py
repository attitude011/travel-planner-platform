import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from backend.app.assistant import ask_assistant, load_llm_config
from backend.app.main import app
from backend.app.models import AssistantRequest

ROOT = Path(__file__).resolve().parents[2]
OLIVIA = {"X-User-Id": "olivia"}
SAM = {"X-User-Id": "sam"}
TRIP: dict[str, Any] = {
    "title": "Lisbon",
    "destinations": ["Lisbon"],
    "start_date": "2026-06-01",
    "end_date": "2026-06-05",
    "budget_summary": {"remaining_usd": "500.00"},
    "itinerary": [
        {"title": "Airport Transfer", "start_at": "2026-06-01T10:00:00+00:00", "end_at": "2026-06-01T12:00:00+00:00"}
    ],
}


def offer(title: str, price: str, **changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "title": title, "price_usd": price, "available": True, "restrictions": [],
        "start_at": "2026-06-02T10:00:00+00:00", "end_at": "2026-06-02T12:00:00+00:00",
    }
    base.update(changes)
    return base


def make_caller(trip_result: dict[str, Any], search_result: dict[str, Any]) -> Any:
    async def caller(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if name == "get_trip_details":
            return trip_result
        return search_result

    return caller


def ask(question: str, caller: Any, category: str | None = None) -> Any:
    request = AssistantRequest(question=question, category=category)
    return asyncio.run(ask_assistant("t1", "olivia", request, "http://x", tool_caller=caller, use_dotenv=False))


@pytest.fixture(autouse=True)
def no_llm(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if request.node.name != "test_eval_live_llm_optional":
        monkeypatch.delenv("LLM_API_KEY", raising=False)


def test_mcp_stdio_exposes_only_read_only_tools() -> None:
    async def list_names() -> list[str]:
        params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "mcp-server" / "server.py")])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.list_tools()
                return sorted([tool.name for tool in result.tools])

    assert asyncio.run(list_names()) == ["get_trip_details", "list_user_trips", "search_trip_offers"]


def test_eval_grounded_budget_restrictions_and_overlap() -> None:
    offers = [
        offer("Cheap Hotel", "300.00", restrictions=["No pets"]),
        offer("Luxury Suite", "800.00", available=False),
        offer("Late Tour", "50.00", start_at="2026-06-01T11:00:00+00:00", end_at="2026-06-01T13:00:00+00:00"),
    ]
    data = {"search_status": "complete", "offers": offers, "warnings": []}
    caller = make_caller({"ok": True, "data": TRIP}, {"ok": True, "data": data})
    response = ask("Recommend a hotel", caller, "accommodation")
    assert response.mode == "deterministic" and response.read_only
    assert "remaining budget is USD 500.00" in response.answer
    assert "Cheap Hotel (USD 300.00): fits the remaining budget. Restrictions: No pets." in response.answer
    assert "Luxury Suite (USD 800.00): exceeds the remaining budget by USD 300.00. Unavailable." in response.answer
    assert "Overlaps with itinerary item 'Airport Transfer'" in response.answer
    assert response.answer.count("Overlaps") == 1


def test_eval_empty_and_failed_tool_handling() -> None:
    trip = {"ok": True, "data": TRIP}
    empty = {"ok": True, "data": {"search_status": "empty", "offers": [], "warnings": []}}
    response = ask("Any hotel stay?", make_caller(trip, empty))
    assert "No accommodation offers were found." in response.answer
    assert "- " not in response.answer

    failed = ask("Any hotel stay?", make_caller(trip, {"ok": False, "error": "boom"}))
    assert "search failed: boom" in failed.answer and "- " not in failed.answer
    assert failed.tools_called[-1].ok is False

    broken = ask("Any hotel stay?", make_caller({"ok": False, "error": "403 nope"}, empty))
    assert "could not load the trip" in broken.answer and len(broken.tools_called) == 1


def test_eval_auth_isolation_and_read_only_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as client:
        body = {"title": "T", "destinations": ["Lisbon"], "start_date": "2026-06-01", "end_date": "2026-06-05", "budget_usd": "1000.00"}
        trip_id = client.post("/trips", json=body, headers=OLIVIA).json()["id"]
        url = "/trips/" + trip_id + "/assistant"
        assert client.post(url, json={"question": "hotel?"}, headers=SAM).status_code == 403
        before = client.get("/trips/" + trip_id, headers=OLIVIA).json()
        for question in ["Please book the hotel", "delete my itinerary"]:
            reply = client.post(url, json={"question": question}, headers=OLIVIA)
            assert reply.status_code == 200
            assert "read-only" in reply.json()["answer"] and reply.json()["tools_called"] == []
        assert client.get("/trips/" + trip_id, headers=OLIVIA).json() == before


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_LLM_EVAL") != "1" or not load_llm_config(use_dotenv=True)["LLM_API_KEY"],
    reason="set RUN_LIVE_LLM_EVAL=1 and LLM_API_KEY (env or .env) to run",
)
def test_eval_live_llm_optional() -> None:
    data = {"search_status": "complete", "offers": [offer("Cheap Hotel", "300.00")], "warnings": []}
    caller = make_caller({"ok": True, "data": TRIP}, {"ok": True, "data": data})
    request = AssistantRequest(question="Which hotel fits my budget?", category="accommodation")
    response = asyncio.run(
        ask_assistant("t1", "olivia", request, "http://x", tool_caller=caller, use_dotenv=True)
    )
    assert response.mode == "llm"
    assert response.read_only is True
    assert "Cheap Hotel" in response.answer or "300" in response.answer
