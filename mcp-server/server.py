"""Read-only MCP tools exposing trip state from the backend to the assistant."""

import os

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("travel-planner-assistant")


def _call_backend(
    method: str,
    path: str,
    user_id: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    base_url = os.environ.get("BACKEND_BASE_URL", "http://127.0.0.1:8000")
    # The backend enforces RBAC/membership from this header; no checks are duplicated here.
    headers = {"X-User-Id": user_id}
    try:
        with httpx.Client(timeout=5.0) as client:
            response = client.request(method, base_url + path, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        return {"ok": False, "status_code": 0, "error": "Backend unreachable: " + str(exc)}

    if response.status_code != 200:
        return {"ok": False, "status_code": response.status_code, "error": response.text}
    try:
        data = response.json()
    except ValueError:
        return {"ok": False, "status_code": response.status_code, "error": "Invalid JSON from backend"}
    return {"ok": True, "status_code": 200, "data": data}


@mcp.tool()
def list_user_trips(user_id: str) -> dict[str, object]:
    """List the trips the given user can access."""
    return _call_backend("GET", "/trips", user_id)


@mcp.tool()
def get_trip_details(user_id: str, trip_id: str) -> dict[str, object]:
    """Get details, itinerary and bookings of one trip."""
    return _call_backend("GET", "/trips/" + trip_id, user_id)


@mcp.tool()
def search_trip_offers(
    user_id: str,
    trip_id: str,
    category: str,
    destination: str,
    starts_on: str,
    ends_on: str,
    travelers: int,
    origin: str | None = None,
    provider_id: str | None = None,
) -> dict[str, object]:
    """Search provider offers for a trip (read-only; nothing is booked)."""
    payload: dict[str, object] = {
        "category": category,
        "destination": destination,
        "startsOn": starts_on,
        "endsOn": ends_on,
        "travelers": travelers,
    }
    if origin is not None:
        payload["origin"] = origin
    if provider_id is not None:
        payload["providerId"] = provider_id
    return _call_backend("POST", "/trips/" + trip_id + "/offers/search", user_id, payload)


if __name__ == "__main__":
    mcp.run()
