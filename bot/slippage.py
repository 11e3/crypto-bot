"""Execution slippage measurement.

Slippage is the gap between the price a decision was made on (the *reference*
price, quoted right before the order went out) and the price the order actually
filled at. Every VBO entry and exit is a market order, so this gap is a real,
recurring cost that the exchange fee alone does not capture.

Sign convention: `pct` and `krw` are positive when the fill was ADVERSE,
whatever the side — a buy that fills above reference and a sell that fills below
reference both report positive slippage. That makes buys and sells directly
comparable and lets "total slippage cost" be a plain sum.

Stdlib only, so `bot.logger` can depend on it without an import cycle.
"""

import csv
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("vbo")


@dataclass(frozen=True)
class Slippage:
    """Measured execution quality of a single fill."""

    reference_price: float
    fill_price: float
    pct: float  # + = adverse
    krw: float  # + = adverse, absolute cost of this fill in KRW


def measure(side: str, reference_price: float, fill_price: float, qty: float) -> Slippage | None:
    """Measure one fill. Returns None when inputs can't produce a meaningful number."""
    if reference_price <= 0 or fill_price <= 0 or qty <= 0:
        return None

    diff = fill_price - reference_price
    if side.upper() == "SELL":
        diff = -diff  # selling below reference is the adverse direction

    return Slippage(
        reference_price=float(reference_price),
        fill_price=float(fill_price),
        pct=diff / reference_price * 100,
        krw=diff * qty,
    )


@dataclass(frozen=True)
class SideStats:
    """Aggregated slippage for one side over a window of trades."""

    fills: int
    avg_pct: float
    worst_pct: float
    total_krw: float


def _file_date(path: Path) -> str:
    """UTC date encoded in `trades_<date>.csv` (and its `.vN.csv` archives)."""
    return path.name.removeprefix("trades_")[:10]


def _trade_files(log_root: Path, account: str, since: str) -> list[Path]:
    """Trade CSVs that can hold rows on or after `since`.

    Rotated archives (`trades_<date>.vN.csv`) are included: a schema change moves
    a whole day of rows into one, and those rows may already carry slippage —
    the per-row check below skips anything that doesn't. Filtering on the date in
    the filename keeps a 30-day window from opening years of accumulated files.
    """
    account_dir = log_root / account
    if not account_dir.is_dir():
        return []
    return sorted(p for p in account_dir.glob("trades_*.csv") if _file_date(p) >= since)


def recent_stats(
    accounts: list[str],
    days: int = 30,
    log_root: Path | str = "logs",
) -> dict[str, SideStats]:
    """Aggregate logged slippage per side across accounts, over the last `days` UTC days.

    Rows written before slippage tracking existed have no value and are skipped,
    so the window fills in gradually rather than reporting a wrong average.
    """
    root = Path(log_root)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    pcts: dict[str, list[float]] = {}
    krw: dict[str, float] = {}

    for account in accounts:
        for path in _trade_files(root, account, cutoff):
            try:
                with path.open(newline="") as f:
                    for row in csv.DictReader(f):
                        if (row.get("date") or "") < cutoff:
                            continue
                        raw_pct = (row.get("slippage_pct") or "").strip()
                        if not raw_pct:
                            continue
                        try:
                            pct = float(raw_pct)
                            cost = float((row.get("slippage_krw") or "0").strip() or 0)
                        except ValueError:
                            continue
                        side = (row.get("side") or "?").upper()
                        pcts.setdefault(side, []).append(pct)
                        krw[side] = krw.get(side, 0.0) + cost
            except OSError as e:
                log.warning(f"Slippage stats: could not read {path}: {e}")

    return {
        side: SideStats(
            fills=len(values),
            avg_pct=sum(values) / len(values),
            worst_pct=max(values),
            total_krw=krw.get(side, 0.0),
        )
        for side, values in pcts.items()
        if values
    }


def report_lines(stats: dict[str, SideStats], days: int) -> list[str]:
    """Telegram (HTML) lines for the daily report. Empty when nothing is measured yet."""
    if not stats:
        return []

    lines = [f"<b>Slippage {days}d</b>"]
    for side in ("BUY", "SELL"):
        s = stats.get(side)
        if not s:
            continue
        fills = f"{s.fills} fill" + ("s" if s.fills != 1 else "")
        lines.append(f"  {side} {s.avg_pct:+.3f}% avg · {s.worst_pct:+.3f}% worst · {fills}")
    # Same convention as the percentages above: positive = what slippage cost.
    # (Negating it here printed a 10,000 KRW cost as "-10,000", reading as a gain.)
    total = sum(s.total_krw for s in stats.values()) or 0.0  # `or` normalizes -0.0
    lines.append(f"  cost {total:+,.0f} KRW")
    return lines


def format_telegram(slip: Slippage | None) -> str:
    """One-line suffix for BUY/SELL notifications, or '' when unmeasured."""
    if slip is None:
        return ""
    return f"\n<i>slip {slip.pct:+.3f}% · cost {slip.krw or 0.0:+,.0f} KRW</i>"
