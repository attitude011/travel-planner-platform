"""Read-only trip assistant: grounds answers in MCP tool output (US-11)."""

import json
import logging
import os
import re
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from .models import AssistantRequest, AssistantResponse, AssistantToolCallOut

ROOT_DIR: Path = Path(__file__).resolve().parents[2]
ToolCaller = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
logger = logging.getLogger("uvicorn.error")

WRITE_WORDS: list[str] = ["book", "booking", "reserve", "buy", "cancel", "delete", "remove", "add", "edit"]
CATEGORY_WORDS: dict[str, list[str]] = {
    "accommodation": ["hotel", "stay", "accommodation"],
    "transport": ["flight", "train", "transport"],
    "activity": ["tour", "activity"],
}
REFUSAL = "I am read-only: I cannot book, cancel, add, edit or remove anything. Use the trip screens for changes."


def load_llm_config(use_dotenv: bool = True) -> dict[str, str]:
    values: dict[str, str] = {}
    env_file = ROOT_DIR / ".env"
    if use_dotenv and env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    config: dict[str, str] = {}
    defaults = {
        "LLM_API_KEY": "",
        "LLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
        "LLM_MODEL": "gemini-3.5-flash-lite",
    }
    for name in defaults:
        config[name] = os.environ.get(name) or values.get(name) or defaults[name]
    return config


class SessionCaller:
    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def __call__(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self.session.call_tool(name, arguments)
        if result.isError:
            return {"ok": False, "error": "MCP tool error"}
        if isinstance(result.structuredContent, dict):
            return result.structuredContent
        for block in result.content:
            if block.type == "text":
                return json.loads(block.text)
        return {"ok": False, "error": "Empty MCP result"}


def wants_write(question: str) -> bool:
    for word in re.findall(r"[a-z]+", question.lower()):
        if word in WRITE_WORDS:
            return True
    return False


def pick_categories(request: AssistantRequest) -> list[str]:
    if request.category is not None:
        return [request.category]
    words = request.question.lower()
    found: list[str] = []
    for category, hints in CATEGORY_WORDS.items():
        for hint in hints:
            if hint in words and category not in found:
                found.append(category)
    if len(found) == 0 and ("recommend" in words or "offer" in words):
        return ["accommodation", "transport", "activity"]
    return found


def overlapping_titles(offer: dict[str, Any], itinerary: list[dict[str, Any]]) -> list[str]:
    titles: list[str] = []
    start = datetime.fromisoformat(offer["start_at"])
    end = datetime.fromisoformat(offer["end_at"])
    for item in itinerary:
        if start < datetime.fromisoformat(item["end_at"]) and datetime.fromisoformat(item["start_at"]) < end:
            titles.append(item["title"])
    return titles


def build_deterministic_answer(trip: dict[str, Any], searches: dict[str, dict[str, Any]]) -> str:
    remaining = Decimal(trip["budget_summary"]["remaining_usd"])
    lines: list[str] = ["Trip " + trip["title"] + ": remaining budget is USD " + str(remaining) + "."]
    for category, result in searches.items():
        if not result.get("ok"):
            lines.append("The " + category + " search failed: " + str(result.get("error")) + ". No offers to report.")
            continue
        data = result["data"]
        if data["search_status"] == "failed":
            lines.append("The " + category + " search failed at the provider. No offers to report.")
        if len(data["offers"]) == 0:
            lines.append("No " + category + " offers were found.")
        for offer in data["offers"]:
            price = Decimal(offer["price_usd"])
            text = "- " + offer["title"] + " (USD " + str(price) + "): "
            if price <= remaining:
                text += "fits the remaining budget."
            else:
                text += "exceeds the remaining budget by USD " + str(price - remaining) + "."
            if not offer["available"]:
                text += " Unavailable."
            if len(offer["restrictions"]) > 0:
                text += " Restrictions: " + "; ".join(offer["restrictions"]) + "."
            for title in overlapping_titles(offer, trip["itinerary"]):
                text += " Overlaps with itinerary item '" + title + "'."
            lines.append(text)
    return "\n".join(lines)


async def ask_llm(config: dict[str, str], question: str, tool_outputs: dict[str, Any]) -> str:
    system = (
        "Answer ONLY from the MCP tool outputs provided. Never invent trips, prices or offers. "
        "Refuse any request to book, cancel, add, edit or remove anything."
    )
    user = "Question: " + question + "\nMCP outputs: " + json.dumps(tool_outputs)
    body = {
        "model": config["LLM_MODEL"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    headers = {"Authorization": "Bearer " + config["LLM_API_KEY"]}
    url = config["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    logger.info("[ASSISTANT] LLM REQUEST -> POST %s | payload=%s", url, json.dumps(body))
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(url, json=body, headers=headers)
    logger.info("[ASSISTANT] LLM RESPONSE <- status=%s | body=%s", response.status_code, response.text)
    response.raise_for_status()
    return str(response.json()["choices"][0]["message"]["content"])


async def answer_with_tools(
    trip_id: str, user_id: str, request: AssistantRequest, call_tool: ToolCaller, use_dotenv: bool
) -> AssistantResponse:
    calls: list[AssistantToolCallOut] = []
    trip_result = await call_tool("get_trip_details", {"user_id": user_id, "trip_id": trip_id})
    if not trip_result.get("ok"):
        message = str(trip_result.get("error"))
        calls.append(AssistantToolCallOut(tool="get_trip_details", ok=False, summary=message))
        return AssistantResponse(
            answer="I could not load the trip, so I cannot answer: " + message,
            mode="deterministic", tools_called=calls, warnings=[],
        )
    trip = trip_result["data"]
    calls.append(AssistantToolCallOut(tool="get_trip_details", ok=True, summary="Loaded " + trip["title"]))

    searches: dict[str, dict[str, Any]] = {}
    for category in pick_categories(request):
        search_args = {
            "user_id": user_id, "trip_id": trip_id, "category": category,
            "destination": trip["destinations"][0], "starts_on": trip["start_date"],
            "ends_on": trip["end_date"], "travelers": 1,
        }
        result = await call_tool("search_trip_offers", search_args)
        searches[category] = result
        if result.get("ok"):
            summary = category + ": " + str(len(result["data"]["offers"])) + " offers"
        else:
            summary = category + ": " + str(result.get("error"))
        calls.append(AssistantToolCallOut(tool="search_trip_offers", ok=bool(result.get("ok")), summary=summary))

    answer = build_deterministic_answer(trip, searches)
    mode = "deterministic"
    warnings: list[str] = []
    config = load_llm_config(use_dotenv)
    if config["LLM_API_KEY"] != "":
        try:
            answer = await ask_llm(config, request.question, {"trip": trip, "searches": searches})
            mode = "llm"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            logger.error(
                "[ASSISTANT] LLM ERROR <- %s: %s (falling back to deterministic)", type(exc).__name__, exc
            )
            warnings.append("LLM unavailable; showing the deterministic answer.")
    return AssistantResponse(answer=answer, mode=mode, tools_called=calls, warnings=warnings)


async def ask_assistant(
    trip_id: str,
    user_id: str,
    request: AssistantRequest,
    backend_base_url: str,
    tool_caller: ToolCaller | None = None,
    use_dotenv: bool = True,
) -> AssistantResponse:
    # Guard runs before any tool or LLM call so a write request can never reach either.
    if wants_write(request.question):
        return AssistantResponse(answer=REFUSAL, mode="deterministic", tools_called=[], warnings=[])
    if tool_caller is not None:
        return await answer_with_tools(trip_id, user_id, request, tool_caller, use_dotenv)

    params = StdioServerParameters(
        command=sys.executable,
        args=[str(ROOT_DIR / "mcp-server" / "server.py")],
        env={"BACKEND_BASE_URL": backend_base_url},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            await session.list_tools()
            return await answer_with_tools(trip_id, user_id, request, SessionCaller(session), use_dotenv)
