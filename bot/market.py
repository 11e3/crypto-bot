"""Market data and VBO signal calculation."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from threading import Lock

import pandas as pd
import pyupbit

from .config import get_config, quotation_limiter

log = logging.getLogger("vbo")

CANDLE_RESET_HOUR = 9  # KST 09:00
KST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class Signal:
    """VBO signal for a single symbol."""

    symbol: str
    target_price: float
    can_buy: bool  # MA conditions met
    should_sell: bool  # Exit conditions met


def get_price(symbol: str) -> float | None:
    """Get current price with up to 3 attempts."""
    ticker = f"KRW-{symbol}"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            quotation_limiter.wait()
            price = pyupbit.get_current_price(ticker)
            if price:
                return float(price)
        except Exception as e:
            last_err = e
            if attempt < 2:
                time.sleep(0.5 * (2**attempt))
    log.error(f"Price fetch failed for {symbol}: {last_err}")
    return None


class DailySignals:
    """Daily VBO signals calculator. Recalculates at 9AM KST."""

    RECALC_RETRY_SEC = 30.0
    RECALC_WAIT_SEC = 20.0  # cap on waiting for another thread's recalc
    STALE_CANDLE_GRACE_SEC = 600.0  # how long to wait for the new daily candle

    def __init__(self) -> None:
        self._signals: dict[str, Signal] = {}
        self._date: str | None = None
        self._next_recalc_at = 0.0
        self._missing = False  # today's set lacks a configured symbol
        self._lock = Lock()  # guards the cached state (never held across I/O)
        self._recalc_lock = Lock()  # serializes recalcs; late callers wait for the winner

    @staticmethod
    def _trading_date() -> str:
        """Get trading date (changes at 9AM KST)."""
        now = datetime.now(KST)
        if now.time() < dt_time(CANDLE_RESET_HOUR):
            now -= timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    @staticmethod
    def _candle_date(df: pd.DataFrame) -> str | None:
        """Trading date of the last daily candle, or None if it can't be read.

        pyupbit indexes daily candles by `candle_date_time_kst`, whose date part
        is exactly the trading date (Upbit's day candle opens at 09:00 KST).
        """
        try:
            return str(df.index[-1].strftime("%Y-%m-%d"))
        except (AttributeError, IndexError, ValueError):
            return None

    def _is_stale(self, df: pd.DataFrame, symbol: str, trading_date: str) -> bool:
        """True when the last candle predates the trading day and we should wait.

        At 09:00:00 the new candle may not have appeared on Upbit's side yet.
        Using the previous day's row would take *yesterday's* open as today's,
        skewing the breakout target for the whole day — the value is cached, so
        there is no second chance. Retrying costs a few seconds of delay.

        Guarded by a grace period: if the candle still looks stale after
        STALE_CANDLE_GRACE_SEC, the assumption is more likely wrong than Upbit
        is, and trading resumes on the data as-is rather than halting for good.
        """
        candle_date = self._candle_date(df)
        if candle_date is None or candle_date >= trading_date:
            return False

        session_age = (datetime.now(KST) - self._session_start()).total_seconds()
        if session_age > self.STALE_CANDLE_GRACE_SEC:
            log.warning(
                f"{symbol} candle still dated {candle_date} at {session_age / 60:.0f} min "
                f"into {trading_date} — proceeding with it"
            )
            return False

        log.info(f"{symbol} daily candle is {candle_date}, waiting for {trading_date}")
        return True

    @staticmethod
    def _session_start() -> datetime:
        """09:00 KST that opened the current trading day."""
        now = datetime.now(KST)
        start = now.replace(hour=CANDLE_RESET_HOUR, minute=0, second=0, microsecond=0)
        return start - timedelta(days=1) if now.time() < dt_time(CANDLE_RESET_HOUR) else start

    def _calculate(self, trading_date: str | None = None) -> dict[str, Signal] | None:
        """Fetch and calculate all signals (V1.1 strategy). Returns signals dict or None on failure."""
        cfg = get_config()
        bars = max(cfg.ma_short, cfg.btc_ma) + 5
        # Taken from the caller so the freshness check and the cache stamp agree
        # even if the call straddles 09:00.
        trading_date = trading_date or self._trading_date()

        # BTC data (market filter for entry)
        try:
            quotation_limiter.wait()
            btc = pyupbit.get_ohlcv("KRW-BTC", interval="day", count=bars)
            if btc is None or len(btc) < cfg.btc_ma + 1:
                log.error("BTC data insufficient")
                return None
            if self._is_stale(btc, "BTC", trading_date):
                return None
            btc_ma = btc["close"].rolling(cfg.btc_ma).mean()
            btc_bull = btc["close"].iloc[-2] > btc_ma.iloc[-2]
        except Exception as e:
            log.error(f"BTC error: {e}")
            return None

        # Each symbol
        signals: dict[str, Signal] = {}
        for symbol in cfg.symbols:
            try:
                quotation_limiter.wait()
                df = pyupbit.get_ohlcv(f"KRW-{symbol}", interval="day", count=bars)
                if df is None or len(df) < cfg.ma_short + 1:
                    log.warning(f"Insufficient data for {symbol}, skipping")
                    continue
                if self._is_stale(df, symbol, trading_date):
                    return None  # retry the whole set rather than trade a stale target

                ema_short = df["close"].ewm(span=cfg.ma_short, adjust=False).mean()
                prev_close = df["close"].iloc[-2]
                prev_ema_short = ema_short.iloc[-2]
                today_open = df["open"].iloc[-1]
                prev_range = df["high"].iloc[-2] - df["low"].iloc[-2]

                if prev_range <= 0:
                    log.warning(
                        f"Invalid prev_range={prev_range} for {symbol} (corrupt OHLCV), skipping"
                    )
                    continue

                # V1.1: Entry = VBO + BTC, Exit = EMA(MA_SHORT)
                coin_ema_bull = prev_close > prev_ema_short
                # Cast to native types: pandas comparisons yield numpy scalars,
                # and numpy.bool is not JSON serializable (breaks TradeLogger).
                signals[symbol] = Signal(
                    symbol=symbol,
                    target_price=float(today_open + prev_range * cfg.noise_ratio),
                    can_buy=bool(btc_bull),  # V1.1: only BTC filter for entry
                    should_sell=not coin_ema_bull,  # V1.1: EMA(MA_SHORT) for exit
                )
            except Exception as e:
                log.error(f"Signal calc failed for {symbol}: {e}")

        if not signals:
            return None

        missing = [s for s in cfg.symbols if s not in signals]
        if missing:
            log.warning(f"Signals missing for: {missing} — trading the rest, will retry")

        log.info(f"Signals calculated: {list(signals.keys())}")
        return signals

    def get(self, symbol: str) -> Signal | None:
        """Get signal for symbol, recalculate if needed."""
        trading_date = self._trading_date()
        self._refresh_if_needed()
        with self._lock:
            if self._date != trading_date:
                return None  # recalculation in flight — fail closed
            return self._signals.get(symbol)

    def all(self) -> dict[str, Signal]:
        """Get all signals, recalculate if needed."""
        trading_date = self._trading_date()
        self._refresh_if_needed()
        with self._lock:
            if self._date != trading_date:
                return {}  # recalculation in flight — fail closed
            return dict(self._signals)

    def wait_for_all(
        self,
        timeout: float,
        poll_sec: float = 5.0,
        should_continue: Callable[[], bool] | None = None,
    ) -> dict[str, Signal]:
        """Return signals, retrying until they arrive or `timeout` seconds pass.

        Blocking — call from a worker thread. Used by the daily report: a
        transient Upbit failure at the 09:00 candle rollover empties the cache
        for RECALC_RETRY_SEC, and a report that fires inside that window would
        otherwise print "(no signal)" for every symbol and never retry.

        `should_continue` is polled between attempts so a shutdown does not have
        to wait out the full timeout; a multi-minute wait here would outlive
        Docker's stop grace period and leave the PID file behind.
        """
        deadline = time.monotonic() + timeout
        while True:
            sigs = self.all()
            if sigs or time.monotonic() >= deadline:
                return sigs
            # Sleep in slices so a stop request is noticed within a second
            slept = 0.0
            while slept < poll_sec:
                if should_continue is not None and not should_continue():
                    return sigs
                step = min(1.0, poll_sec - slept)
                time.sleep(step)
                slept += step

    def _refresh_if_needed(self) -> None:
        """Bring the cache up to date, blocking if another thread is already on it.

        At the 09:00 KST rollover every account loop asks for signals within the
        same second. Only one thread does the HTTP work; the rest block on
        `_recalc_lock` and pick up its result, instead of being told "not ready"
        and reporting an empty signal set (which surfaced as "(no signal)" in the
        daily report whenever it landed inside the recalc window).

        `_next_recalc_at` is purely a failure backoff: it is set after a recalc
        fails or comes back without some symbol, so a dead API is not hammered
        once per loop tick. A partial set is served meanwhile — caching it as
        final would leave the missing symbol unsold and unbought all day.
        """
        # Fast path: cache is current, or we are inside the post-failure backoff.
        with self._lock:
            if self._date == self._trading_date() and not self._missing:
                return
            if time.time() < self._next_recalc_at:
                return

        # One recalc at a time. Whoever loses the race waits here and then finds
        # the fresh signals in the double-check below. The wait is bounded:
        # pyupbit issues its HTTP requests without a timeout, and an indefinite
        # hold would pile every account loop onto this lock with no recovery.
        if not self._recalc_lock.acquire(timeout=self.RECALC_WAIT_SEC):
            log.warning(f"Signal recalc still running after {self.RECALC_WAIT_SEC:.0f}s; skipping")
            return
        try:
            # Re-read the date: crossing 09:00 while blocked above would otherwise
            # stamp today's fresh signals with yesterday's date, and every reader
            # would then fail closed on the mismatch.
            trading_date = self._trading_date()
            with self._lock:
                if self._date == trading_date and not self._missing:
                    return  # winner already refreshed while we waited
                if time.time() < self._next_recalc_at:
                    return  # winner failed; respect its backoff

            # Recalculate outside the state lock (blocking HTTP I/O)
            new_signals = self._calculate(trading_date)

            with self._lock:
                same_day = self._date == trading_date
                if new_signals:
                    self._signals = {**self._signals, **new_signals} if same_day else new_signals
                    self._date = trading_date
                    self._missing = any(s not in self._signals for s in get_config().symbols)
                    self._next_recalc_at = (
                        time.time() + self.RECALC_RETRY_SEC if self._missing else 0.0
                    )
                elif same_day:
                    # Filling in a missing symbol failed; the rest is still today's.
                    self._next_recalc_at = time.time() + self.RECALC_RETRY_SEC
                else:
                    # Fail-closed: never serve stale signals across trading dates.
                    self._signals = {}
                    self._next_recalc_at = time.time() + self.RECALC_RETRY_SEC
        finally:
            self._recalc_lock.release()
