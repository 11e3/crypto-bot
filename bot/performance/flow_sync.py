"""Pull KRW deposits/withdrawals from Upbit into `data/flows.csv`.

Runs once a day from the bot's daily report. Dedupes by Upbit's uuid so
re-runs are a no-op once each flow is recorded. Only *settled* KRW flows are
recorded — a finished deposit settles to `ACCEPTED`, a finished withdrawal to
`DONE`; pending/rejected ones are skipped.

Sign convention (matches what TWR expects):

* Deposit  flow_krw = +(amount − fee)   (net amount that hit the balance)
* Withdraw flow_krw = −(amount + fee)   (gross amount that left the balance)

Date convention: `done_at` (the moment Upbit settled the flow), converted
to UTC date. The bot's daily snapshot at 09:00 KST = 00:00 UTC means the
first snapshot to *include* a flow is on the next UTC date after settlement.
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from .equity import DEFAULT_FLOWS_PATH, Flow, merge_flows

log = logging.getLogger("vbo")

# Upbit's terminal "completed" state differs by flow type: a finished deposit
# settles to ACCEPTED, a finished withdrawal to DONE. Comparing case-insensitively
# also tolerates Upbit's older lowercase state values. Filtering both flow types
# on ACCEPTED (the deposit-only value) silently dropped every completed withdrawal.
_TERMINAL_STATE = {"deposit": "ACCEPTED", "withdraw": "DONE"}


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


def _collect_flows(account: _AccountSource) -> list[Flow]:
    flows: list[Flow] = []

    try:
        deposits = account.api.get_deposit_list("KRW") or []
    except Exception as e:
        log.warning(f"[{account.name}] deposit list fetch failed: {e}")
        deposits = []
    for record in deposits:
        f = _flow_from_record(record, sign=+1, account_name=account.name, kind="deposit")
        if f is not None:
            flows.append(f)

    try:
        withdraws = account.api.get_withdraw_list("KRW") or []
    except Exception as e:
        log.warning(f"[{account.name}] withdraw list fetch failed: {e}")
        withdraws = []
    for record in withdraws:
        f = _flow_from_record(record, sign=-1, account_name=account.name, kind="withdraw")
        if f is not None:
            flows.append(f)

    return flows


def sync_flows(
    accounts: Sequence[tuple[str, _UpbitLike]],
    *,
    path: Path = DEFAULT_FLOWS_PATH,
) -> int:
    """Pull KRW deposits/withdraws from each account, dedupe, append.

    Returns the count of new flows added. Re-runs after first sync are
    no-ops as long as no new flows have settled.
    """
    sources = [_AccountSource(name=n, api=a) for n, a in accounts]
    collected: list[Flow] = []
    for src in sources:
        collected.extend(_collect_flows(src))

    if not collected:
        return 0
    return merge_flows(collected, path=path)
