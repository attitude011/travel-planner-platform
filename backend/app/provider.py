import os

import httpx
from pydantic import BaseModel

DEFAULT_PROVIDER_BASE_URL: str = "http://127.0.0.1:8001/v1"
DEFAULT_PROVIDER_TOKEN: str = "travel-demo-token"
PROVIDER_TIMEOUT_SECONDS: float = 5.0


class ProviderResponse(BaseModel):
    status_code: int
    body: dict[str, object]


def _request(
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    idempotency_key: str | None = None,
) -> ProviderResponse:
    # Read at call time so tests can override the environment.
    base_url = os.environ.get("PROVIDER_BASE_URL", DEFAULT_PROVIDER_BASE_URL)
    token = os.environ.get("PROVIDER_TOKEN", DEFAULT_PROVIDER_TOKEN)
    headers: dict[str, str] = {"Authorization": "Bearer " + token}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key

    try:
        with httpx.Client(base_url=base_url, timeout=PROVIDER_TIMEOUT_SECONDS) as client:
            response = client.request(method, path, json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        return ProviderResponse(
            status_code=0, body={"code": "PROVIDER_UNREACHABLE", "message": str(exc)}
        )
    except httpx.RequestError as exc:
        return ProviderResponse(
            status_code=0, body={"code": "PROVIDER_UNREACHABLE", "message": str(exc)}
        )

    try:
        body = response.json()
    except ValueError:
        body = {"code": "INVALID_PROVIDER_RESPONSE", "message": response.text}
    if not isinstance(body, dict):
        body = {"code": "INVALID_PROVIDER_RESPONSE", "message": response.text}
    return ProviderResponse(status_code=response.status_code, body=body)


def search_offers(payload: dict[str, object]) -> ProviderResponse:
    return _request("POST", "/offers/search", payload=payload)


def get_offer(offer_id: str) -> ProviderResponse:
    return _request("GET", "/offers/" + offer_id)


def create_booking(payload: dict[str, object], idempotency_key: str) -> ProviderResponse:
    return _request("POST", "/bookings", payload=payload, idempotency_key=idempotency_key)


def get_booking_by_reference(client_reference: str) -> ProviderResponse:
    return _request("GET", "/bookings/by-reference/" + client_reference)


def get_booking(booking_id: str) -> ProviderResponse:
    return _request("GET", "/bookings/" + booking_id)
