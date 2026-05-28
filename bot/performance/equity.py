"""Equity history + capital flows: CSV-backed daily snapshots.

Two CSVs serve as the contract between the bot (writer) and the Twitter
automation (reader):

* `data/equity_history.csv` — daily total-equity snapshots.
* `data/flows.csv` — capital flows (deposits + / withdrawals -). Optional;
  empty file means no flows, and returns degrade to raw equity ratios.

Both files are atomic-written (tmp + rename) so a crashed write can't
corrupt them. Both writers are idempotent on dedup keys (date for equity,
upbit_uuid for flows) so re-running on the same day overwrites cleanly.
"""

import csv
from dataclasses import dataclass, field
from datetime import date as date_t
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path("data/equity_history.csv")
DEFAULT_FLOWS_PATH = Path("data/flows.csv")

_EQUITY_FIELDS = ["date", "equity"]
_FLOW_FIELDS = ["date", "flow_krw", "note", "upbit_uuid"]


@dataclass(frozen=True)
class EquityPoint:
    """One day's total-equity snapshot (KRW)."""

    date: date_t
    equity: float


@dataclass(frozen=True)
class Flow:
    """A capital flow: deposit (+) or withdrawal (−) in KRW.

    Convention: `date` is the UTC settlement date — when the flow actually
    happened, as reported by Upbit's `done_at`. Snapshots are taken at
    00:00 UTC, so a flow with date D is first reflected in the snapshot
    dated D+1; `metrics.nav_series` aligns the two via a half-open
    `[prev.date, cur.date)` interval so the flow nets out of the right
    snapshot transition.
    """

    date: date_t
    flow: float
    note: str = ""
    upbit_uuid: str = field(default="")  # empty for manual entries


# ---------------------------------------------------------------------------
# Equity history
# ---------------------------------------------------------------------------


def load(path: Path = DEFAULT_PATH) -> list[EquityPoint]:
    """Load equity history, sorted ascending by date."""
    if not path.exists():
        raise FileNotFoundError(f"Equity history not found: {path}")

    points: list[EquityPoint] = []
    with path.open() as f:
        reader = csv.DictReader(f)
        if (
            reader.fieldnames is None
            or "date" not in reader.fieldnames
            or "equity" not in reader.fieldnames
        ):
            raise ValueError(f"Invalid equity CSV header: {reader.fieldnames!r}")
        for row in reader:
            raw_date = row["date"].strip()
            raw_eq = row["equity"].strip()
            if not raw_date or not raw_eq:
                continue
            points.append(
                EquityPoint(
                    date=datetime.strptime(raw_date, "%Y-%m-%d").date(),
                    equity=float(raw_eq),
                )
            )

    points.sort(key=lambda p: p.date)
    return points


def append_snapshot(
    equity: float,
    *,
    snapshot_date: date_t | None = None,
    path: Path = DEFAULT_PATH,
) -> None:
    """Append (or replace) a snapshot for `snapshot_date` (default: today UTC).

    Atomic via tmp-file + rename so a crashed write can't corrupt the file.
    """
    snapshot_date = snapshot_date or datetime.now(timezone.utc).date()
    path.parent.mkdir(parents=True, exist_ok=True)

    existing = load(path) if path.exists() else []
    existing = [p for p in existing if p.date != snapshot_date]
    existing.append(EquityPoint(date=snapshot_date, equity=float(equity)))
    existing.sort(key=lambda p: p.date)

    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(_EQUITY_FIELDS)
        for p in existing:
            writer.writerow([p.date.isoformat(), f"{p.equity:.2f}"])
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Capital flows
# ---------------------------------------------------------------------------


def load_flows(path: Path = DEFAULT_FLOWS_PATH) -> list[Flow]:
    """Load capital flows, sorted by date. Returns [] if file is missing."""
    if not path.exists():
        return []

    flows: list[Flow] = []
    with path.open() as f:
        reader = csv.DictReader(f)
        if (
            reader.fieldnames is None
            or "date" not in reader.fieldnames
            or "flow_krw" not in reader.fieldnames
        ):
            raise ValueError(f"Invalid flows CSV header: {reader.fieldnames!r}")
        for row in reader:
            raw_date = row["date"].strip()
            raw_flow = row["flow_krw"].strip()
            if not raw_date or not raw_flow:
                continue
            flows.append(
                Flow(
                    date=datetime.strptime(raw_date, "%Y-%m-%d").date(),
                    flow=float(raw_flow),
                    note=row.get("note", "").strip(),
                    upbit_uuid=row.get("upbit_uuid", "").strip(),
                )
            )

    flows.sort(key=lambda f: (f.date, f.upbit_uuid))
    return flows


def save_flows(flows: list[Flow], path: Path = DEFAULT_FLOWS_PATH) -> None:
    """Atomic write of the full flows list."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(_FLOW_FIELDS)
        for fl in sorted(flows, key=lambda x: (x.date, x.upbit_uuid)):
            writer.writerow([fl.date.isoformat(), f"{fl.flow:.2f}", fl.note, fl.upbit_uuid])
    tmp.replace(path)


def merge_flows(new: list[Flow], path: Path = DEFAULT_FLOWS_PATH) -> int:
    """Merge `new` into the flows file, deduping by upbit_uuid.

    Returns the count of flows actually added. Manual entries (empty
    upbit_uuid) are never deduped against each other — they stack.
    """
    existing = load_flows(path)
    known = {f.upbit_uuid for f in existing if f.upbit_uuid}
    added = [f for f in new if not f.upbit_uuid or f.upbit_uuid not in known]
    if not added:
        return 0
    save_flows(existing + added, path)
    return len(added)
