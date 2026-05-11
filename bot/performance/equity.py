"""Equity history: CSV-backed daily snapshots.

The CSV is the contract between the bot (writer) and the Twitter automation
(reader). Format:

    date,equity
    2024-01-01,17000000.00
    2024-01-02,17050000.00
    ...

One row per UTC date. `append_snapshot` is idempotent — re-running on the
same day overwrites that day's value rather than duplicating it.
"""

import csv
from dataclasses import dataclass
from datetime import date as date_t
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_PATH = Path("data/equity_history.csv")


@dataclass(frozen=True)
class EquityPoint:
    """One day's total-equity snapshot (KRW)."""

    date: date_t
    equity: float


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
        writer.writerow(["date", "equity"])
        for p in existing:
            writer.writerow([p.date.isoformat(), f"{p.equity:.2f}"])
    tmp.replace(path)
