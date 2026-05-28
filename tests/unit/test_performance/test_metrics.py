"""Tests for bot.performance.metrics."""

from datetime import date, timedelta

import pytest

from bot.performance.equity import EquityPoint, Flow
from bot.performance.metrics import (
    daily_returns,
    daily_returns_twr,
    daily_snapshot,
    drawdown_series,
    drawdown_series_twr,
    monthly_snapshot,
    nav_series,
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


class TestNavSeriesNoFlows:
    """Without flows, NAV should mirror raw equity ratios exactly."""

    def test_matches_raw_ratios(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 150.0])
        nav = nav_series(pts, ())
        assert nav[0] == pytest.approx(1.0)
        assert nav[1] == pytest.approx(2.0)
        assert nav[2] == pytest.approx(1.5)


class TestNavSeriesWithFlows:
    """A deposit/withdrawal must NOT change the NAV — TWR isolates trading P&L."""

    def test_deposit_does_not_move_nav(self) -> None:
        # Snapshot 1/1: 100 (start). Deposit 50 settles during 1/1 UTC.
        # Snapshot 1/2: 150 (post-deposit, no trading). NAV stays at 1.0.
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 150.0),
        ]
        flows = [Flow(date(2024, 1, 1), 50.0, "deposit")]
        nav = nav_series(pts, flows)
        assert nav[-1] == pytest.approx(1.0)

    def test_withdrawal_does_not_move_nav(self) -> None:
        # Snapshot 1/1: 100. Withdrawal 20 settles during 1/1 UTC.
        # Snapshot 1/2: 80 (post-withdrawal, no trading). NAV = 1.0.
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 80.0),
        ]
        flows = [Flow(date(2024, 1, 1), -20.0, "withdraw")]
        nav = nav_series(pts, flows)
        assert nav[-1] == pytest.approx(1.0)

    def test_trade_plus_deposit_separates_correctly(self) -> None:
        # Snapshot 1/1: 100. Trade +10% then deposit 50 during 1/1 UTC.
        # Snapshot 1/2: 160. NAV should reflect 10% trading, not inflated 60%.
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 160.0),
        ]
        flows = [Flow(date(2024, 1, 1), 50.0, "deposit")]
        nav = nav_series(pts, flows)
        assert nav[-1] == pytest.approx(1.10)

    def test_flow_before_inception_is_ignored(self) -> None:
        """A flow dated before points[0].date is already in starting equity."""
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 110.0),
        ]
        flows = [Flow(date(2023, 12, 31), 100.0, "initial deposit")]
        nav = nav_series(pts, flows)
        # Flow is outside every [prev.date, cur.date) interval → ignored.
        assert nav[-1] == pytest.approx(1.10)

    def test_flow_sync_date_convention_end_to_end(self) -> None:
        """A withdrawal recorded by flow_sync (date = settle UTC) must net out
        of the snapshot it first lands in (the next-day snapshot).

        Regression for the bug where a 1M KRW withdrawal on day D showed up
        as a -10% trading return because nav_series searched (prev, cur]
        instead of [prev, cur) and missed the flow dated D.
        """
        pts = [
            EquityPoint(date(2025, 5, 27), 10_000_000.0),  # pre-withdraw snapshot
            EquityPoint(date(2025, 5, 28),  9_000_000.0),  # post-withdraw snapshot
        ]
        # Upbit-style: settle UTC date = day the flow happened.
        flows = [Flow(date(2025, 5, 27), -1_000_000.0, "withdraw")]
        nav = nav_series(pts, flows)
        assert nav[-1] == pytest.approx(1.0)  # TWR neutral, no fake loss


class TestDailyReturnsTwr:
    def test_no_flows_matches_raw(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 110.0, 99.0])
        assert daily_returns_twr(pts, ()) == pytest.approx(daily_returns(pts))

    def test_deposit_neutralized(self) -> None:
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 150.0),
        ]
        flows = [Flow(date(2024, 1, 1), 50.0, "deposit")]
        rets = daily_returns_twr(pts, flows)
        assert rets[0] == pytest.approx(0.0)


class TestDailySnapshotWithFlows:
    def test_today_return_excludes_deposit(self) -> None:
        pts = [
            EquityPoint(date(2024, 1, 1), 100.0),
            EquityPoint(date(2024, 1, 2), 165.0),  # trade +10%, then +50 deposit
        ]
        flows = [Flow(date(2024, 1, 1), 50.0, "deposit")]
        snap = daily_snapshot(pts, flows)
        # (165 - 50) / 100 - 1 = 15%
        assert snap.today_return == pytest.approx(0.15)


class TestTrackRecordWithFlows:
    def test_withdrawal_does_not_appear_as_drawdown(self) -> None:
        """The key TWR guarantee: a withdrawal-induced equity drop must NOT
        show up in Max DD. Otherwise capital flows poison the risk metric."""
        # 100 → 200 (real +100%) → 100 (withdraw 100, no trading) → 110 (real +10%)
        # Withdrawal settled during day 1/2 UTC → first reflected in 1/3 snapshot.
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 100.0, 110.0])
        flows = [Flow(date(2024, 1, 2), -100.0, "withdraw 100")]
        tr = track_record(pts, flows)
        # NAV = [1.0, 2.0, 2.0 (withdrawal is neutral), 2.2]
        # No drawdown ever — running max stays at NAV.
        assert tr.max_dd == pytest.approx(0.0)
        assert tr.total_return == pytest.approx(1.2)  # 2.2 - 1

    def test_drawdown_after_real_loss(self) -> None:
        """Real losses still show up in Max DD even when flows are present."""
        # 100 → 200 (+100%) → 150 (-25% real) → 200 (+33%) → 250 (deposit 50, no trade)
        # Deposit settled during day 1/4 UTC → first reflected in 1/5 snapshot.
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 150.0, 200.0, 250.0])
        flows = [Flow(date(2024, 1, 4), 50.0, "deposit")]
        tr = track_record(pts, flows)
        # NAV after step 3 = NAV[1] * (150/200) = 2.0 * 0.75 = 1.5 → DD = -25%
        assert tr.max_dd == pytest.approx(-0.25)


class TestDrawdownSeriesTwr:
    def test_no_flows_matches_raw(self) -> None:
        pts = _series(date(2024, 1, 1), [100.0, 200.0, 100.0, 150.0])
        assert drawdown_series_twr(pts, ()) == pytest.approx(drawdown_series(pts))
