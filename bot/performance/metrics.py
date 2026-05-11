"""Performance metric calculations.

Two distinct drawdown concepts — they are NOT the same MDD:

* `dd_from_peak`  Current equity vs. all-time-high. Dynamic, often 0 (at ATH).
                  Lives in the daily tweet body — "where are we right now."
* `max_dd`        Worst historical peak-to-trough drawdown. Static once
                  realized. Lives in the chart stats panel.

Annualization uses 365 trading days because crypto markets are 24/7.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as date_t
from datetime import timedelta

from .equity import EquityPoint

TRADING_DAYS_PER_YEAR = 365


@dataclass(frozen=True)
class DailySnapshot:
    """Daily-changing metrics: belong in the tweet body."""

    today_return: float
    mtd_return: float
    ytd_return: float
    dd_from_peak: float  # <= 0; 0 means current equity is the ATH
    as_of: date_t


@dataclass(frozen=True)
class TrackRecord:
    """Slow-changing metrics: belong on the chart stats panel."""

    inception: date_t
    as_of: date_t
    total_return: float
    cagr: float
    sharpe: float
    calmar: float
    max_dd: float  # <= 0; historical worst peak-to-trough


@dataclass(frozen=True)
class MonthlySnapshot:
    """Monthly metrics for the 1st-of-month tweet.

    Reports on the just-closed month relative to the latest snapshot date.
    """

    month_return: float
    ytd_return: float
    last_12m_returns: list[tuple[str, float]]  # [("YYYY-MM", return), ...]
    as_of: date_t


def daily_returns(points: Sequence[EquityPoint]) -> list[float]:
    """Period-over-period returns. Length is len(points) - 1."""
    out: list[float] = []
    for i in range(1, len(points)):
        prev_eq = points[i - 1].equity
        cur_eq = points[i].equity
        out.append(cur_eq / prev_eq - 1 if prev_eq > 0 else 0.0)
    return out


def drawdown_series(points: Sequence[EquityPoint]) -> list[float]:
    """Per-point drawdown from running maximum (<= 0)."""
    running_max = 0.0
    out: list[float] = []
    for p in points:
        running_max = max(running_max, p.equity)
        out.append(p.equity / running_max - 1 if running_max > 0 else 0.0)
    return out


def _last_on_or_before(points: Sequence[EquityPoint], cutoff: date_t) -> EquityPoint | None:
    last: EquityPoint | None = None
    for p in points:
        if p.date <= cutoff:
            last = p
        else:
            break
    return last


def daily_snapshot(points: Sequence[EquityPoint]) -> DailySnapshot:
    """Daily-tweet metrics, computed against the latest point."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for daily snapshot")

    latest = points[-1]
    prev = points[-2]
    today_ret = latest.equity / prev.equity - 1 if prev.equity > 0 else 0.0

    prev_month_end = latest.date.replace(day=1) - timedelta(days=1)
    mtd_base = _last_on_or_before(points, prev_month_end)
    if mtd_base and mtd_base.equity > 0:
        mtd = latest.equity / mtd_base.equity - 1
    else:
        # No history before this month — fall back to inception.
        mtd = latest.equity / points[0].equity - 1 if points[0].equity > 0 else 0.0

    prev_year_end = date_t(latest.date.year - 1, 12, 31)
    ytd_base = _last_on_or_before(points, prev_year_end)
    if ytd_base and ytd_base.equity > 0:
        ytd = latest.equity / ytd_base.equity - 1
    else:
        ytd = latest.equity / points[0].equity - 1 if points[0].equity > 0 else 0.0

    ath = max(p.equity for p in points)
    dd_peak = latest.equity / ath - 1 if ath > 0 else 0.0

    return DailySnapshot(
        today_return=today_ret,
        mtd_return=mtd,
        ytd_return=ytd,
        dd_from_peak=dd_peak,
        as_of=latest.date,
    )


def track_record(points: Sequence[EquityPoint]) -> TrackRecord:
    """Slow-changing stats-panel metrics over the full history."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for track record")

    first = points[0]
    last = points[-1]
    total_ret = last.equity / first.equity - 1 if first.equity > 0 else 0.0

    days = (last.date - first.date).days
    if days > 0 and first.equity > 0:
        cagr = (last.equity / first.equity) ** (365.25 / days) - 1
    else:
        cagr = 0.0

    rets = daily_returns(points)
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        std = math.sqrt(var)
        sharpe = (mean / std) * math.sqrt(TRADING_DAYS_PER_YEAR) if std > 0 else 0.0
    else:
        sharpe = 0.0

    dd = drawdown_series(points)
    max_dd = min(dd) if dd else 0.0
    calmar = cagr / abs(max_dd) if max_dd < 0 else 0.0

    return TrackRecord(
        inception=first.date,
        as_of=last.date,
        total_return=total_ret,
        cagr=cagr,
        sharpe=sharpe,
        calmar=calmar,
        max_dd=max_dd,
    )


def _month_key(d: date_t) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def monthly_snapshot(points: Sequence[EquityPoint]) -> MonthlySnapshot:
    """Metrics for the 1st-of-month tweet: reports the just-closed month."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for monthly snapshot")

    latest = points[-1]
    first_of_this_month = latest.date.replace(day=1)
    prev_month_end = first_of_this_month - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    base_cutoff = prev_month_start - timedelta(days=1)

    base = _last_on_or_before(points, base_cutoff)
    end = _last_on_or_before(points, prev_month_end)
    if base and end and base.equity > 0:
        month_ret = end.equity / base.equity - 1
    elif end and end.equity > 0 and points[0].equity > 0:
        month_ret = end.equity / points[0].equity - 1
    else:
        month_ret = 0.0

    prev_year_end = date_t(prev_month_end.year - 1, 12, 31)
    ytd_base = _last_on_or_before(points, prev_year_end)
    if ytd_base and end and ytd_base.equity > 0:
        ytd = end.equity / ytd_base.equity - 1
    elif end and end.equity > 0 and points[0].equity > 0:
        ytd = end.equity / points[0].equity - 1
    else:
        ytd = 0.0

    monthly: list[tuple[str, float]] = []
    cursor_end = prev_month_end
    for _ in range(12):
        cursor_start = cursor_end.replace(day=1)
        cursor_prev = cursor_start - timedelta(days=1)
        m_end = _last_on_or_before(points, cursor_end)
        m_base = _last_on_or_before(points, cursor_prev)
        if m_end and m_base and m_base.equity > 0 and m_end.date >= cursor_start:
            r = m_end.equity / m_base.equity - 1
            monthly.append((_month_key(cursor_end), r))
        if cursor_prev < points[0].date:
            break
        cursor_end = cursor_prev
    monthly.reverse()

    return MonthlySnapshot(
        month_return=month_ret,
        ytd_return=ytd,
        last_12m_returns=monthly,
        as_of=end.date if end else latest.date,
    )
