"""Pull KRW deposits/withdrawals from Upbit into `data/flows.csv`.

Runs once a day from the bot's daily report. Dedupes by Upbit's uuid so
re-runs are a no-op once each flow is recorded. Only *settled* KRW flows are
recorded — a finished deposit settles to `ACCEPTED`, a finished withdrawal to
`DONE`; pending/rejected ones are skipped.

Sign convention (matches what TWR expects):

* Deposit  flow_krw = +(amount − fee)   (net amount that hit the balance)
* Withdraw flow_krw = −(amount + fee)   (gross amount that left the balance)

Fetching: the lists are read with `UpbitFlowClient`, which sends the query as
URL parameters. pyupbit's own `get_deposit_list` / `get_withdraw_list` send it
as a GET *body*; since 2026-11-30 Upbit answers that with a 403 HTML page,
which pyupbit swallows and turns into `None`. That read as "no flows" and a
withdrawal was booked as a trading loss. A failed fetch is therefore an error
here (`FlowSyncError`), never an empty list.

Date convention: `done_at` (the moment Upbit settled the flow), converted
to UTC date. The bot's daily snapshot at 09:00 KST = 00:00 UTC means the
first snapshot to *include* a flow is on the next UTC date after settlement.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

import requests

from .equity import DEFAULT_FLOWS_PATH, Flow, merge_flows

log = logging.getLogger("vbo")

# Upbit's terminal "completed" state differs by flow type: a finished deposit
# settles to ACCEPTED, a finished withdrawal to DONE. Comparing case-insensitively
# also tolerates Upbit's older lowercase state values. Filtering both flow types
# on ACCEPTED (the deposit-only value) silently dropped every completed withdrawal.
_TERMINAL_STATE = {"deposit": "ACCEPTED", "withdraw": "DONE"}


_API_BASE = "https://api.upbit.com/v1"
_PAGE_LIMIT = 100
_MAX_PAGES = 20
_TIMEOUT_SEC = 10


class FlowSyncError(RuntimeError):
    """One or more flow lists could not be fetched.

    Raised *after* the flows that were fetched have been merged; `added` is
    how many of those were new.
    """

    def __init__(self, failures: list[str], added: int) -> None:
        super().__init__("; ".join(failures))
        self.failures = failures
        self.added = added


class _SignsRequests(Protocol):
    def _request_headers(self, query: Any = None) -> dict: ...


class UpbitFlowClient:
    """Reads deposit / withdraw lists with the query in the URL.

    Wraps a `pyupbit.Upbit` only for its request signing. Raises on any
    non-200 or non-list answer instead of returning None.
    """

    def __init__(self, api: _SignsRequests) -> None:
        self._api = api

    def _list(self, resource: str, currency: str) -> list[dict]:
        out: list[dict] = []
        for page in range(1, _MAX_PAGES + 1):
            query: dict[str, str | int] = {"currency": currency, "limit": _PAGE_LIMIT, "page": page}
            resp = requests.get(
                f"{_API_BASE}/{resource}",
                headers=self._api._request_headers(query),
                params=query,
                timeout=_TIMEOUT_SEC,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"{resource} HTTP {resp.status_code}")
            rows = resp.json()
            if not isinstance(rows, list):
                raise RuntimeError(f"{resource} returned {type(rows).__name__}, not a list")
            out.extend(rows)
            if len(rows) < _PAGE_LIMIT:
                break
        return out

    def get_deposit_list(self, currency: str) -> list[dict]:
        return self._list("deposits", currency)

    def get_withdraw_list(self, currency: str) -> list[dict]:
        return self._list("withdraws", currency)


class _UpbitLike(Protocol):
    def get_deposit_list(self, currency: str) -> list[dict] | None: ...
    def get_withdraw_list(self, currency: str) -> list[dict] | None: ...


@dataclass(frozen=True)
class _AccountSource:
    """Pairs a display name with an Upbit-like client."""

    name: str
    api: _UpbitLike


def _parse_done_at_to_utc_date(raw: object) -> datetime | None:
    """Parse Upbit's `done_at` (e.g. '2024-03-15T11:24:53+09:00') to UTC date.

    Returns None for missing/unparseable input. Naive timestamps are
    interpreted as UTC (Upbit always returns offsets, so this is just a
    defensive fallback).
    """
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _flow_from_record(
    record: dict,
    *,
    sign: int,
    account_name: str,
    kind: str,
) -> Flow | None:
    """Convert an Upbit deposit/withdraw record into a Flow.

    `sign` is +1 for deposits, -1 for withdraws. Returns None for non-KRW,
    not-yet-settled (see `_TERMINAL_STATE`), or malformed records.
    """
    if not isinstance(record, dict):
        return None
    if record.get("currency") != "KRW":
        return None
    state = record.get("state")
    if not isinstance(state, str) or state.upper() != _TERMINAL_STATE.get(kind):
        return None

    uuid = record.get("uuid")
    if not isinstance(uuid, str) or not uuid:
        return None

    settled = _parse_done_at_to_utc_date(record.get("done_at"))
    if settled is None:
        # Fall back to created_at if Upbit hasn't filled done_at yet.
        settled = _parse_done_at_to_utc_date(record.get("created_at"))
    if settled is None:
        return None

    try:
        amount = float(record.get("amount", 0) or 0)
        fee = float(record.get("fee", 0) or 0)
    except (TypeError, ValueError):
        return None

    # Deposit nets the fee out of the inflow; withdrawal sees both amount and fee leave.
    flow_krw = amount - fee if sign > 0 else -(amount + fee)

    if flow_krw == 0:
        return None

    return Flow(
        date=settled.date(),
        flow=flow_krw,
        note=f"{kind} ({account_name})",
        upbit_uuid=uuid,
    )


def _collect_flows(account: _AccountSource) -> tuple[list[Flow], list[str]]:
    """Fetch one account's flows. Returns (flows, failure messages).

    A list that raises or comes back as None is a failure, not "no flows":
    pyupbit returns None when it swallowed an API error.
    """
    flows: list[Flow] = []
    failures: list[str] = []

    fetchers = (
        ("deposit", +1, account.api.get_deposit_list),
        ("withdraw", -1, account.api.get_withdraw_list),
    )
    for kind, sign, fetch in fetchers:
        try:
            records = fetch("KRW")
            if records is None:
                raise RuntimeError("no answer (None)")
        except Exception as e:
            log.warning(f"[{account.name}] {kind} list fetch failed: {e}")
            failures.append(f"{account.name} {kind} list: {e}")
            continue
        for record in records:
            f = _flow_from_record(record, sign=sign, account_name=account.name, kind=kind)
            if f is not None:
                flows.append(f)

    return flows, failures


def sync_flows(
    accounts: Sequence[tuple[str, _UpbitLike]],
    *,
    path: Path = DEFAULT_FLOWS_PATH,
) -> int:
    """Pull KRW deposits/withdraws from each account, dedupe, append.

    Returns the count of new flows added. Re-runs after first sync are
    no-ops as long as no new flows have settled.

    Raises `FlowSyncError` if any list could not be fetched - after merging
    whatever was fetched, so one failing list does not hold back the rest.
    """
    sources = [_AccountSource(name=n, api=a) for n, a in accounts]
    collected: list[Flow] = []
    failures: list[str] = []
    for src in sources:
        flows, failed = _collect_flows(src)
        collected.extend(flows)
        failures.extend(failed)

    added = merge_flows(collected, path=path) if collected else 0
    if failures:
        raise FlowSyncError(failures, added)
    return added
