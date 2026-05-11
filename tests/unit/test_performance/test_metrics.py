"""Tests for bot.performance.metrics."""

from datetime import date, timedelta

import pytest

from bot.performance.equity import EquityPoint
from bot.performance.metrics import (
    daily_returns,
    daily_snapshot,
    drawdown_series,
    monthly_snapshot,
    track_record,
)


def _series(start: date, equities: list[float]) -> list[EquityPoint]:
    return [EquityPoint(start + timedelta(days=i), e) for i, e in enumerate(equities)]


class TestDailyReturns:
    def test_computes_per_period(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 99.0])
        rets = daily_returns(pts)
        assert rets[0] == pytest.approx(0.10)
        assert rets[1] == pytest.approx(-0.10)


class TestDrawdownSeries:
    def test_no_drawdown_when_monotonic(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 120.0])
        assert drawdown_series(pts) == pytest.approx([0.0, 0.0, 0.0])

    def test_drawdown_from_peak(self) -> None:
        # 100, 120 (peak), 90 (=> -25%), 100 (=> -16.6%)
        pts = _series(date(2024, 1, 1), [100.0, 120.0, 90.0, 100.0])
        dd = drawdown_series(pts)
        assert dd[1] == pytest.approx(0.0)
        assert dd[2] == pytest.approx(-0.25)
        assert dd[3] == pytest.approx(-1 / 6, abs=1e-6)


class TestDailySnapshot:
    def test_today_return(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0])
        snap = daily_snapshot(pts)
        assert snap.today_return == pytest.approx(0.10)

    def test_mtd_uses_prev_month_end(self) -> None:
        pts = [
            EquityPoint(date(2024, 1, 31), 100.0),
            EquityPoint(date(2024, 2, 1), 105.0),
            EquityPoint(date(2024, 2, 2), 110.0),
        ]
        snap = daily_snapshot(pts)
        assert snap.mtd_return == pytest.approx(0.10)  # 110 / 100 - 1

    def test_ytd_uses_prev_year_end(self) -> None:
        pts = [
            EquityPoint(date(2023, 12, 31), 100.0),
            EquityPoint(date(2024, 1, 1), 105.0),
            EquityPoint(date(2024, 6, 15), 120.0),
        ]
        snap = daily_snapshot(pts)
        assert snap.ytd_return == pytest.approx(0.20)

    def test_dd_from_peak_zero_at_ath(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 120.0])
        snap = daily_snapshot(pts)
        assert snap.dd_from_peak == pytest.approx(0.0)

    def test_dd_from_peak_when_below(self) -> None:
        # ATH 120, current 96 -> -20%
        pts = _series(date(2024, 1, 1), [100.0, 120.0, 96.0])
        snap = daily_snapshot(pts)
        assert snap.dd_from_peak == pytest.approx(-0.20)

    def test_requires_at_least_two_points(self) -> None:
        with pytest.raises(ValueError):
            daily_snapshot(_series(date(2024, 1, 1), [100.0]))

    def test_as_of_is_latest(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 120.0])
        snap = daily_snapshot(pts)
        assert snap.as_of == date(2024, 1, 3)


class TestTrackRecord:
    def test_total_return(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 200.0])
        tr = track_record(pts)
        assert tr.total_return == pytest.approx(1.0)

    def test_inception_and_as_of(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 120.0])
        tr = track_record(pts)
        assert tr.inception == date(2024, 1, 1)
        assert tr.as_of == date(2024, 1, 3)

    def test_max_dd_is_worst_historical(self) -> None:
        # 100 → 200 (peak) → 100 (DD -50%) → 150
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 100.0, 150.0])
        tr = track_record(pts)
        assert tr.max_dd == pytest.approx(-0.5)

    def test_max_dd_distinct_from_dd_from_peak(self) -> None:
        """Max DD is historical worst; DD from peak is current. After recovery
        they diverge — this is the key distinction the design hinges on."""
        # 100 → 200 → 120 (worst, -40%) → 240 (new ATH)
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 120.0, 240.0])
        snap = daily_snapshot(pts)
        tr = track_record(pts)
        assert snap.dd_from_peak == pytest.approx(0.0)  # at ATH right now
        assert tr.max_dd == pytest.approx(-0.4)  # but we had a -40% trough

    def test_cagr_doubling_in_a_year(self) -> None:
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2025, 1, 1), 200.0),
        ]
        tr = track_record(pts)
        assert tr.cagr == pytest.approx(1.0, rel=0.01)

    def test_calmar_with_flat_history_is_zero(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 120.0])
        tr = track_record(pts)
        assert tr.calmar == 0.0  # no realized drawdown -> 0 by convention

    def test_sharpe_zero_when_constant(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 100.0, 100.0, 100.0])
        tr = track_record(pts)
        assert tr.sharpe == 0.0

    def test_sharpe_positive_when_drifting_up(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 101.0, 100.5, 102.0, 102.5, 103.0])
        tr = track_record(pts)
        assert tr.sharpe > 0


class TestMonthlySnapshot:
    def test_prev_month_return(self) -> None:
        # End-of-Jan: 100; End-of-Feb: 110; Mar 1: 110 → Feb's return = +10%
        pts = [
            EquityPoint(date(2024, 1, 31), 100.0),
            EquityPoint(date(2024, 2, 15), 105.0),
            EquityPoint(date(2024, 2, 29), 110.0),
            EquityPoint(date(2024, 3, 1), 110.0),
        ]
        ms = monthly_snapshot(pts)
        assert ms.month_return == pytest.approx(0.10)
        assert ms.as_of == date(2024, 2, 29)

    def test_last_12m_caps_at_history(self) -> None:
        # Only a few months of history → fewer than 12 bars, no crash.
        pts = [
            EquityPoint(date(2024, 1, 31), 100.0),
            EquityPoint(date(2024, 2, 29), 105.0),
            EquityPoint(date(2024, 3, 1), 105.0),
        ]
        ms = monthly_snapshot(pts)
        assert len(ms.last_12m_returns) <= 12

    def test_ytd_at_year_start(self) -> None:
        # End-of-Dec 2024 → 100, end-of-Jan 2025 → 110, Feb 1 → 110.
        # On Feb 1, "month" = Jan = +10%, YTD = +10%.
        pts = [
            EquityPoint(date(2024, 12, 31), 100.0),
            EquityPoint(date(2025, 1, 31), 110.0),
            EquityPoint(date(2025, 2, 1), 110.0),
        ]
        ms = monthly_snapshot(pts)
        assert ms.month_return == pytest.approx(0.10)
        assert ms.ytd_return == pytest.approx(0.10)
