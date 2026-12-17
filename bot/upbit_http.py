"""Signed Upbit GET requests that carry their query in the URL.

pyupbit sends the query of its signed GETs as a request *body*. Since
2026-11-30 Upbit answers those with a 403 HTML page, which pyupbit swallows and
returns as None. `get_order` and the deposit/withdraw lists are affected;
`get_balances` (no query) and the order POSTs are not.
"""

from typing import Any, Protocol

import requests

_API_BASE = "https://api.upbit.com/v1"
_TIMEOUT_SEC = 10


class SignsRequests(Protocol):
    """The part of `pyupbit.Upbit` used here: request signing."""

    def _request_headers(self, query: Any = None) -> dict: ...


def signed_get(api: SignsRequests, resource: str, query: dict[str, str | int]) -> Any:
    """GET `resource` and return the decoded JSON. Raises on any non-200 answer."""
    resp = requests.get(
        f"{_API_BASE}/{resource}",
        headers=api._request_headers(query),
        params=query,
        timeout=_TIMEOUT_SEC,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"{resource} HTTP {resp.status_code}")
    return resp.json()
