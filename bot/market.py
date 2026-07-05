"""Market data and VBO signal calculation."""

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from threading import Lock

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

    def __init__(self) -> None:
        self._signals: dict[str, Signal] = {}
        self._date: str | None = None
        self._next_recalc_at = 0.0
        self._lock = Lock()

    @staticmethod
    def _trading_date() -> str:
        """Get trading date (changes at 9AM KST)."""
        now = datetime.now(KST)
        if now.time() < dt_time(CANDLE_RESET_HOUR):
            now -= timedelta(days=1)
        return now.strftime("%Y-%m-%d")

    def _calculate(self) -> dict[str, Signal] | None:
        """Fetch and calculate all signals (V1.1 strategy). Returns signals dict or None on failure."""
        cfg = get_config()
        bars = max(cfg.ma_short, cfg.btc_ma) + 5

        # BTC data (market filter for entry)
        try:
            quotation_limiter.wait()
            btc = pyupbit.get_ohlcv("KRW-BTC", interval="day", count=bars)
            if btc is None or len(btc) < cfg.btc_ma + 1:
                log.error("BTC data insufficient")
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

                # V1.1: Entry = VBO + BTC, Exit = EMA5
                coin_ema5_bull = prev_close > prev_ema_short
                # Cast to native types: pandas comparisons yield numpy scalars,
                # and numpy.bool is not JSON serializable (breaks TradeLogger).
                signals[symbol] = Signal(
                    symbol=symbol,
                    target_price=float(today_open + prev_range * cfg.noise_ratio),
                    can_buy=bool(btc_bull),  # V1.1: only BTC filter for entry
                    should_sell=not coin_ema5_bull,  # V1.1: EMA5 for exit
                )
            except Exception as e:
                log.error(f"Signal calc failed for {symbol}: {e}")

        if not signals:
            return None

        missing = [s for s in cfg.symbols if s not in signals]
        if missing:
            log.warning(f"Signals missing for: {missing} — trading with partial set")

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

    def _refresh_if_needed(self) -> None:
        trading_date = self._trading_date()
        now = time.time()

        # Fast path: check under lock without doing I/O
        with self._lock:
            if self._date == trading_date:
                return
            if now < self._next_recalc_at:
                return
            # Reserve the recalc slot so other threads skip while we work
            self._next_recalc_at = now + self.RECALC_RETRY_SEC

        # Recalculate outside the lock (blocking HTTP I/O)
        new_signals = self._calculate()

        with self._lock:
            if new_signals:
                self._signals = new_signals
                self._date = trading_date
                self._next_recalc_at = 0.0
            else:
                # Fail-closed: never serve stale signals across trading dates.
                self._signals = {}
                # _next_recalc_at already set to now + RECALC_RETRY_SEC above
