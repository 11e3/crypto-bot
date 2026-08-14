"""Tests for bot.market module."""

import json
import threading
import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from bot.market import (
    KST,
    DailySignals,
    Signal,
    get_price,
)


class TestSignal:
    """Tests for Signal dataclass."""

    def test_signal_creation(self) -> None:
        """Should create signal with all fields."""
        signal = Signal(
            symbol="BTC",
            target_price=50000.0,
            can_buy=True,
            should_sell=False,
        )

        assert signal.symbol == "BTC"
        assert signal.target_price == 50000.0
        assert signal.can_buy is True
        assert signal.should_sell is False

    def test_signal_is_frozen(self) -> None:
        """Should be immutable."""
        signal = Signal(
            symbol="BTC",
            target_price=50000.0,
            can_buy=True,
            should_sell=False,
        )

        with pytest.raises(AttributeError):
            signal.target_price = 60000.0  # type: ignore


class TestGetPrice:
    """Tests for get_price function."""

    def test_get_price_success(self, mock_upbit: MagicMock) -> None:
        """Should return price on success."""
        mock_upbit.get_current_price.return_value = 50000.0

        price = get_price("BTC")

        assert price == 50000.0
        mock_upbit.get_current_price.assert_called_once_with("KRW-BTC")

    def test_get_price_returns_none_on_error(self, mock_upbit: MagicMock) -> None:
        """Should return None on error."""
        mock_upbit.get_current_price.side_effect = Exception("API Error")

        price = get_price("BTC")

        assert price is None

    def test_get_price_returns_none_on_no_data(self, mock_upbit: MagicMock) -> None:
        """Should return None when no price data."""
        mock_upbit.get_current_price.return_value = None

        price = get_price("BTC")

        assert price is None


class TestDailySignals:
    """Tests for DailySignals class."""

    @pytest.fixture
    def signals(self) -> DailySignals:
        """Create fresh DailySignals instance."""
        return DailySignals()

    @pytest.fixture
    def mock_config(self) -> MagicMock:
        """Mock config."""
        with patch("bot.market.get_config") as mock:
            mock.return_value = MagicMock(
                symbols=("BTC", "ETH"),
                ma_short=5,
                btc_ma=20,
                noise_ratio=0.5,
            )
            yield mock

    def test_trading_date_before_9am(self) -> None:
        """Should return previous date before 9AM KST."""
        # 8:59 AM KST
        mock_time = datetime(2024, 1, 15, 8, 59, tzinfo=KST)

        with patch("bot.market.datetime") as mock_dt:
            mock_dt.now.return_value = mock_time

            result = DailySignals._trading_date()

        assert result == "2024-01-14"

    def test_trading_date_after_9am(self) -> None:
        """Should return current date after 9AM KST."""
        # 9:01 AM KST
        mock_time = datetime(2024, 1, 15, 9, 1, tzinfo=KST)

        with patch("bot.market.datetime") as mock_dt:
            mock_dt.now.return_value = mock_time

            result = DailySignals._trading_date()

        assert result == "2024-01-15"

    def test_calculate_success(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should calculate signals successfully."""
        mock_upbit.get_ohlcv.return_value = sample_ohlcv

        result = signals._calculate()

        assert result is not None
        assert "BTC" in result
        assert "ETH" in result

    def test_calculate_btc_data_insufficient(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        """Should return None when BTC data insufficient."""
        mock_upbit.get_ohlcv.return_value = None

        result = signals._calculate()

        assert result is None

    def test_calculate_signal_values(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should calculate correct target price."""
        mock_upbit.get_ohlcv.return_value = sample_ohlcv

        result = signals._calculate()
        assert result is not None
        signal = result.get("BTC")

        assert signal is not None
        # target = today_open + (prev_high - prev_low) * noise_ratio
        # today_open = 129 (last row open)
        # prev_range = 133 - 123 = 10 (second to last row high - low)
        # target = 129 + 10 * 0.5 = 134
        expected_target = (
            sample_ohlcv["open"].iloc[-1]
            + (sample_ohlcv["high"].iloc[-2] - sample_ohlcv["low"].iloc[-2]) * 0.5
        )
        assert signal.target_price == expected_target

    def test_calculate_signal_fields_are_native_json_serializable_types(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Signal fields must be native Python types, not numpy scalars.

        Pandas comparisons yield numpy.bool, which json.dumps rejects —
        this crashed the buy path AFTER the order filled (signal_data
        serialization in TradeLogger), sending a false "Buy failed" alert.
        """
        mock_upbit.get_ohlcv.return_value = sample_ohlcv

        result = signals._calculate()

        assert result is not None
        for signal in result.values():
            assert type(signal.can_buy) is bool
            assert type(signal.should_sell) is bool
            assert type(signal.target_price) is float
            # The exact serialization the buy/sell paths perform
            json.dumps(
                {
                    "can_buy": signal.can_buy,
                    "signal_target_price": signal.target_price,
                    "should_sell": signal.should_sell,
                },
                sort_keys=True,
            )

    def test_get_triggers_recalculate_on_new_day(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should recalculate when date changes."""
        mock_upbit.get_ohlcv.return_value = sample_ohlcv
        signals._date = "2024-01-01"  # Old date

        with patch.object(DailySignals, "_trading_date", return_value="2024-01-15"):
            signals.get("BTC")

        # Should have recalculated
        assert signals._date == "2024-01-15"

    def test_all_returns_all_signals(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should return all calculated signals."""
        mock_upbit.get_ohlcv.return_value = sample_ohlcv

        with patch.object(DailySignals, "_trading_date", return_value="2024-01-15"):
            result = signals.all()

        assert len(result) == 2
        assert "BTC" in result
        assert "ETH" in result

    def test_calculate_returns_none_on_btc_exception(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
    ) -> None:
        """Should return None when BTC fetch raises exception."""
        mock_upbit.get_ohlcv.side_effect = RuntimeError("btc api down")

        result = signals._calculate()

        assert result is None

    def test_calculate_returns_none_when_all_symbol_data_missing(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should return None when no symbol signal is generated."""
        mock_upbit.get_ohlcv.side_effect = [sample_ohlcv, None, None]

        result = signals._calculate()

        assert result is None

    def test_calculate_continues_on_symbol_exception(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should continue when one symbol fails and still build others."""

        def _side_effect(ticker: str, **_: object):
            if ticker == "KRW-BTC":
                return sample_ohlcv
            if ticker == "KRW-ETH":
                raise RuntimeError("eth error")
            return sample_ohlcv

        mock_upbit.get_ohlcv.side_effect = _side_effect

        result = signals._calculate()

        assert result is not None
        assert "BTC" in result

    def test_all_does_not_recalculate_when_date_unchanged(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Should return cached signals when trading date unchanged."""
        mock_upbit.get_ohlcv.return_value = sample_ohlcv
        with patch.object(DailySignals, "_trading_date", return_value="2024-01-15"):
            result = signals.all()
            before = dict(result)
            result2 = signals.all()

        assert result2 == before

    def test_all_clears_stale_signals_when_recalculate_fails(self, signals: DailySignals) -> None:
        """Should fail-closed and clear stale signals on date rollover failure."""
        signals._date = "2024-01-14"
        signals._signals = {
            "BTC": Signal("BTC", 50000.0, can_buy=True, should_sell=False),
        }

        with (
            patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
            patch.object(DailySignals, "_calculate", return_value=None),
        ):
            result = signals.all()

        assert result == {}

    def test_all_applies_retry_backoff_after_failed_recalculate(
        self, signals: DailySignals
    ) -> None:
        """Should avoid repeated recalc attempts within backoff window."""
        signals._date = "2024-01-14"

        with (
            patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
            patch.object(DailySignals, "_calculate", return_value=None) as mock_calc,
            patch("bot.market.time.time") as mock_time,
        ):
            mock_time.side_effect = [1000.0, 1000.0, 1005.0, 1005.0]
            signals.all()
            signals.all()

        assert mock_calc.call_count == 1

    def test_all_returns_empty_while_recalculation_in_flight(self, signals: DailySignals) -> None:
        """Should not serve stale previous-day signals while rollover recalc is in flight."""
        signals._date = "2024-01-14"
        signals._signals = {"BTC": Signal("BTC", 50000.0, can_buy=True, should_sell=False)}
        signals._next_recalc_at = 1030.0  # another thread reserved the recalc slot

        with (
            patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
            patch("bot.market.time.time", return_value=1000.0),  # before recalc completes
        ):
            result = signals.all()

        assert result == {}

    def test_get_returns_none_while_recalculation_in_flight(self, signals: DailySignals) -> None:
        """Should not serve stale previous-day signal for a symbol while rollover recalc is in flight."""
        signals._date = "2024-01-14"
        signals._signals = {"BTC": Signal("BTC", 50000.0, can_buy=True, should_sell=False)}
        signals._next_recalc_at = 1030.0

        with (
            patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
            patch("bot.market.time.time", return_value=1000.0),
        ):
            result = signals.get("BTC")

        assert result is None

    def test_all_waits_for_in_flight_recalculation(self, signals: DailySignals) -> None:
        """A caller arriving mid-recalc gets the fresh signals, not an empty dict.

        This was the intermittent "(no signal)" daily report: the report thread
        asked for signals in the second after the 09:00 rollover, while an
        account loop was already fetching, and was told the set was empty.
        """
        fresh = {"BTC": Signal("BTC", 50000.0, can_buy=True, should_sell=False)}
        started = threading.Event()
        release = threading.Event()
        results: dict[str, dict] = {}

        def slow_calculate(_trading_date=None) -> dict:
            started.set()
            release.wait(5)
            return fresh

        with (
            patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
            patch.object(DailySignals, "_calculate", side_effect=slow_calculate) as mock_calc,
        ):
            winner = threading.Thread(target=lambda: results.__setitem__("winner", signals.all()))
            winner.start()
            assert started.wait(5), "recalc never started"

            late = threading.Thread(target=lambda: results.__setitem__("late", signals.all()))
            late.start()
            time.sleep(0.05)  # let the latecomer reach the recalc lock
            release.set()
            winner.join(5)
            late.join(5)

        assert results["winner"] == fresh
        assert results["late"] == fresh, "latecomer was served an empty signal set"
        assert mock_calc.call_count == 1, "recalc should not be duplicated"

    def test_wait_for_all_retries_until_signals_arrive(self, signals: DailySignals) -> None:
        """Daily report path: keep polling through a transient fetch failure."""
        fresh = {"BTC": Signal("BTC", 50000.0, can_buy=True, should_sell=False)}

        with patch.object(DailySignals, "all", side_effect=[{}, {}, fresh]) as mock_all:
            result = signals.wait_for_all(timeout=10, poll_sec=0)

        assert result == fresh
        assert mock_all.call_count == 3

    def test_wait_for_all_gives_up_at_timeout(self, signals: DailySignals) -> None:
        """Must not block the report forever when Upbit stays down."""
        with patch.object(DailySignals, "all", return_value={}):
            result = signals.wait_for_all(timeout=0, poll_sec=0)

        assert result == {}

    def test_refresh_gives_up_when_another_recalc_hangs(self, signals: DailySignals) -> None:
        """pyupbit has no HTTP timeout — an unbounded wait would pile up every loop."""
        signals._recalc_lock.acquire()  # stand in for a wedged winner
        try:
            with (
                patch.object(DailySignals, "_trading_date", return_value="2024-01-15"),
                patch.object(DailySignals, "RECALC_WAIT_SEC", 0.05),
                patch.object(DailySignals, "_calculate") as mock_calc,
            ):
                assert signals.all() == {}  # fail-closed, as before the lock existed
            mock_calc.assert_not_called()
        finally:
            signals._recalc_lock.release()

    def test_recalc_stamps_the_date_read_after_the_lock(self, signals: DailySignals) -> None:
        """Crossing 09:00 while blocked must stamp the new date, not the one read before."""
        fresh = {"BTC": Signal("BTC", 1.0, can_buy=True, should_sell=False)}

        with (
            patch.object(
                DailySignals,
                "_trading_date",
                side_effect=["2024-01-14", "2024-01-14", "2024-01-15"],
            ),
            patch.object(DailySignals, "_calculate", return_value=fresh),
        ):
            signals.all()

        assert signals._date == "2024-01-15"

    def test_calculate_waits_for_the_new_daily_candle(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """At 09:00 Upbit may not have opened the new candle — yesterday's open is not today's."""
        stale = sample_ohlcv.copy()
        stale.index = stale.index - pd.Timedelta(days=1)
        mock_upbit.get_ohlcv.return_value = stale

        with patch.object(DailySignals, "_session_start", return_value=datetime.now(KST)):
            assert signals._calculate() is None  # retry rather than cache a wrong target

    def test_calculate_proceeds_once_the_grace_period_passes(
        self,
        signals: DailySignals,
        mock_upbit: MagicMock,
        mock_config: MagicMock,
        sample_ohlcv: pd.DataFrame,
    ) -> None:
        """Never halt trading for good on a freshness assumption that may be wrong."""
        stale = sample_ohlcv.copy()
        stale.index = stale.index - pd.Timedelta(days=1)
        mock_upbit.get_ohlcv.return_value = stale
        long_ago = datetime.now(KST) - timedelta(seconds=DailySignals.STALE_CANDLE_GRACE_SEC + 60)

        with patch.object(DailySignals, "_session_start", return_value=long_ago):
            assert signals._calculate() is not None

    def test_wait_for_all_aborts_on_shutdown(self, signals: DailySignals) -> None:
        """A multi-minute wait must not outlive a stop request (Docker kills the container)."""
        with (
            patch.object(DailySignals, "all", return_value={}) as mock_all,
            patch("bot.market.time.sleep") as mock_sleep,
        ):
            result = signals.wait_for_all(timeout=300, poll_sec=5, should_continue=lambda: False)

        assert result == {}
        assert mock_all.call_count == 1
        mock_sleep.assert_not_called()
