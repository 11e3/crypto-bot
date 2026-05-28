"""Performance metric calculations (time-weighted return).

All public metrics are computed from a NAV (net asset value) series, which
isolates trading P&L from capital flows. A deposit of 10M KRW makes raw
equity jump 10M; the NAV stays put.

NAV construction:

    NAV[0]  = 1.0
    flow_i  = sum of flows with date in [points[i-1].date, points[i].date)
    r_i     = (equity[i] − flow_i) / equity[i-1] − 1
    NAV[i]  = NAV[i-1] * (1 + r_i)

Flow.date is the UTC date the flow settled (see `flow_sync.py`). Snapshots
are taken at 00:00 UTC daily, so a flow settled on date D happens between
the snapshot dated D (pre-flow state) and the snapshot dated D+1 (post-flow
state), and therefore appears in the half-open interval `[D, D+1)`.

All return ratios (today / MTD / YTD / total / monthly bars / drawdowns)
are derived from NAV — that's the "TWR" guarantee.

Two distinct drawdown concepts — they are NOT the same MDD:

* `dd_from_peak`  Current NAV vs. all-time-high NAV. Dynamic, often 0.
                  Lives in the daily tweet body — "where are we right now."
* `max_dd`        Worst historical peak-to-trough on the NAV series. Static
                  once realized. Lives in the chart stats panel.

Annualization uses 365 trading days because crypto markets are 24/7.
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date as date_t
from datetime import timedelta

from .equity import EquityPoint, Flow

TRADING_DAYS_PER_YEAR = 365


@dataclass(frozen=True)
class DailySnapshot:
    """Daily-changing metrics: belong in the tweet body."""

    today_return: float
    mtd_return: float
    ytd_return: float
    dd_from_peak: float  # <= 0; 0 means current NAV is the ATH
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
    max_dd: float  # <= 0; historical worst peak-to-trough on NAV


@dataclass(frozen=True)
class MonthlySnapshot:
    """Monthly metrics for the 1st-of-month tweet.

    Reports on the just-closed month relative to the latest snapshot date.
    """

    month_return: float
    ytd_return: float
    last_12m_returns: list[tuple[str, float]]  # [("YYYY-MM", return), ...]
    as_of: date_t


# ---------------------------------------------------------------------------
# Raw (no-flow) helpers — exposed for tests and chart annotations only.
# Internal metric code uses NAV-based variants below.
# ---------------------------------------------------------------------------


def daily_returns(points: Sequence[EquityPoint]) -> list[float]:
    """Raw period-over-period equity returns (no flow adjustment).

    Length is len(points) - 1. Distorts on deposit/withdrawal days; use
    `daily_returns_twr` for performance reporting.
    """
    out: list[float] = []
    for i in range(1, len(points)):
        prev_eq = points[i - 1].equity
        cur_eq = points[i].equity
        out.append(cur_eq / prev_eq - 1 if prev_eq > 0 else 0.0)
    return out


def drawdown_series(points: Sequence[EquityPoint]) -> list[float]:
    """Raw per-point drawdown from running maximum (<= 0)."""
    running_max = 0.0
    out: list[float] = []
    for p in points:
        running_max = max(running_max, p.equity)
        out.append(p.equity / running_max - 1 if running_max > 0 else 0.0)
    return out


# ---------------------------------------------------------------------------
# TWR core: NAV series + flow-adjusted helpers
# ---------------------------------------------------------------------------


def _flows_by_date(flows: Sequence[Flow]) -> dict[date_t, float]:
    out: dict[date_t, float] = {}
    for f in flows:
        out[f.date] = out.get(f.date, 0.0) + f.flow
    return out


def nav_series(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> list[float]:
    """Time-weighted NAV series, NAV[0] = 1.0.

    Flow.date is the UTC settlement date. The snapshot dated D is taken at
    00:00 UTC on D, so a flow with date D was settled *after* that snapshot
    and is first reflected in the snapshot dated D+1. To attribute the flow
    to the right snapshot transition we match in `[prev.date, cur.date)`.

    A flow with date < points[0].date falls outside every interval and is
    therefore ignored — it was already baked into the starting equity.
    """
    if not points:
        return []

    flow_map = _flows_by_date(flows)
    nav: list[float] = [1.0]
    for i in range(1, len(points)):
        prev_eq = points[i - 1].equity
        cur_eq = points[i].equity
        # Sum flows in [prev.date, cur.date) — flows that settled between
        # the prev snapshot (00:00 UTC prev.date) and the cur snapshot
        # (00:00 UTC cur.date). Handles gaps in snapshots.
        flow_in_period = 0.0
        d = points[i - 1].date
        while d < points[i].date:
            flow_in_period += flow_map.get(d, 0.0)
            d += timedelta(days=1)
        r = (cur_eq - flow_in_period) / prev_eq - 1 if prev_eq > 0 else 0.0
        nav.append(nav[-1] * (1 + r))
    return nav


def daily_returns_twr(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> list[float]:
    """Flow-adjusted daily returns derived from NAV."""
    nav = nav_series(points, flows)
    return [nav[i] / nav[i - 1] - 1 for i in range(1, len(nav))]


def drawdown_series_twr(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> list[float]:
    """Drawdown on the NAV series."""
    nav = nav_series(points, flows)
    running_max = 0.0
    out: list[float] = []
    for v in nav:
        running_max = max(running_max, v)
        out.append(v / running_max - 1 if running_max > 0 else 0.0)
    return out


def _last_index_on_or_before(points: Sequence[EquityPoint], cutoff: date_t) -> int | None:
    last: int | None = None
    for i, p in enumerate(points):
        if p.date <= cutoff:
            last = i
        else:
            break
    return last


# ---------------------------------------------------------------------------
# Public metric calculations
# ---------------------------------------------------------------------------


def daily_snapshot(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> DailySnapshot:
    """Daily-tweet metrics derived from the NAV series."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for daily snapshot")

    nav = nav_series(points, flows)
    latest = points[-1]

    today_ret = nav[-1] / nav[-2] - 1 if nav[-2] > 0 else 0.0

    prev_month_end = latest.date.replace(day=1) - timedelta(days=1)
    mtd_idx = _last_index_on_or_before(points, prev_month_end)
    if mtd_idx is not None and nav[mtd_idx] > 0:
        mtd = nav[-1] / nav[mtd_idx] - 1
    else:
        mtd = nav[-1] / nav[0] - 1 if nav[0] > 0 else 0.0

    prev_year_end = date_t(latest.date.year - 1, 12, 31)
    ytd_idx = _last_index_on_or_before(points, prev_year_end)
    if ytd_idx is not None and nav[ytd_idx] > 0:
        ytd = nav[-1] / nav[ytd_idx] - 1
    else:
        ytd = nav[-1] / nav[0] - 1 if nav[0] > 0 else 0.0

    nav_max = max(nav)
    dd_peak = nav[-1] / nav_max - 1 if nav_max > 0 else 0.0

    return DailySnapshot(
        today_return=today_ret,
        mtd_return=mtd,
        ytd_return=ytd,
        dd_from_peak=dd_peak,
        as_of=latest.date,
    )


def track_record(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> TrackRecord:
    """Slow-changing stats-panel metrics derived from the NAV series."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for track record")

    nav = nav_series(points, flows)
    first = points[0]
    last = points[-1]
    total_ret = nav[-1] - 1  # NAV starts at 1.0

    days = (last.date - first.date).days
    cagr = nav[-1] ** (365.25 / days) - 1 if days > 0 and nav[-1] > 0 else 0.0

    rets = daily_returns_twr(points, flows)
    if len(rets) >= 2:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        std = math.sqrt(var)
        sharpe = (mean / std) * math.sqrt(TRADING_DAYS_PER_YEAR) if std > 0 else 0.0
    else:
        sharpe = 0.0

    dd = drawdown_series_twr(points, flows)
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


def monthly_snapshot(
    points: Sequence[EquityPoint],
    flows: Sequence[Flow] = (),
) -> MonthlySnapshot:
    """Metrics for the 1st-of-month tweet, derived from NAV."""
    if len(points) < 2:
        raise ValueError("Need at least 2 equity points for monthly snapshot")

    nav = nav_series(points, flows)
    latest = points[-1]
    first_of_this_month = latest.date.replace(day=1)
    prev_month_end = first_of_this_month - timedelta(days=1)
    prev_month_start = prev_month_end.replace(day=1)
    base_cutoff = prev_month_start - timedelta(days=1)

    base_idx = _last_index_on_or_before(points, base_cutoff)
    end_idx = _last_index_on_or_before(points, prev_month_end)

    if base_idx is not None and end_idx is not None and nav[base_idx] > 0:
        month_ret = nav[end_idx] / nav[base_idx] - 1
    elif end_idx is not None and nav[0] > 0:
        month_ret = nav[end_idx] / nav[0] - 1
    else:
        month_ret = 0.0

    prev_year_end = date_t(prev_month_end.year - 1, 12, 31)
    ytd_base_idx = _last_index_on_or_before(points, prev_year_end)
    if ytd_base_idx is not None and end_idx is not None and nav[ytd_base_idx] > 0:
        ytd = nav[end_idx] / nav[ytd_base_idx] - 1
    elif end_idx is not None and nav[0] > 0:
        ytd = nav[end_idx] / nav[0] - 1
    else:
        ytd = 0.0

    monthly: list[tuple[str, float]] = []
    cursor_end = prev_month_end
    for _ in range(12):
        cursor_start = cursor_end.replace(day=1)
        cursor_prev = cursor_start - timedelta(days=1)
        m_end_idx = _last_index_on_or_before(points, cursor_end)
        m_base_idx = _last_index_on_or_before(points, cursor_prev)
        if (
            m_end_idx is not None
            and m_base_idx is not None
            and nav[m_base_idx] > 0
            and points[m_end_idx].date >= cursor_start
        ):
            r = nav[m_end_idx] / nav[m_base_idx] - 1
            monthly.append((_month_key(cursor_end), r))
        if cursor_prev < points[0].date:
            break
        cursor_end = cursor_prev
    monthly.reverse()

    end_date = points[end_idx].date if end_idx is not None else latest.date
    return MonthlySnapshot(
        month_return=month_ret,
        ytd_return=ytd,
        last_12m_returns=monthly,
        as_of=end_date,
    )
