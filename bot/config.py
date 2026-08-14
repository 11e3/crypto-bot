"""Configuration management."""

import json as _json
import logging
import os
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

log = logging.getLogger("vbo")


def load_env(path: str = ".env") -> None:
    """Load environment variables from .env file."""
    env_file = Path(path)
    if not env_file.exists():
        return

    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if value and value[0] in ('"', "'"):
            quote = value[0]
            # Find closing quote, skipping escaped quotes
            i = 1
            while i < len(value):
                if value[i] == "\\" and i + 1 < len(value):
                    i += 2  # skip escaped character
                elif value[i] == quote:
                    break
                else:
                    i += 1
            if i < len(value):
                value = value[1:i].replace("\\" + quote, quote)
            else:
                log.warning(f"Unclosed quote in .env for key '{key}', value may be truncated")
                value = value[1:].split("#")[0].strip()
        else:
            value = value.split("#")[0].strip()
        if key and key not in os.environ:
            os.environ[key] = value


class RateLimiter:
    """Simple rate limiter using minimum interval between calls."""

    def __init__(self, calls_per_second: float) -> None:
        self._min_interval = 1.0 / calls_per_second
        self._last_call = 0.0
        self._lock = Lock()

    def wait(self) -> None:
        """Block until rate limit allows next call."""
        with self._lock:
            now = time.time()
            elapsed = now - self._last_call
            sleep_time = self._min_interval - elapsed if elapsed < self._min_interval else 0.0
            self._last_call = now + sleep_time  # Reserve slot before releasing lock
        if sleep_time > 0:
            time.sleep(sleep_time)


# Upbit API rate limiters (with safety margin)
order_limiter = RateLimiter(8)  # 10 req/s limit
quotation_limiter = RateLimiter(25)  # 30 req/s limit


@dataclass(frozen=True)
class Config:
    """Immutable bot configuration."""

    symbols: tuple[str, ...]
    ma_short: int  # Used for exit condition only
    btc_ma: int  # Used for entry condition
    noise_ratio: float
    telegram_token: str
    telegram_chat_id: str

    # Trading constants
    FEE: float = 0.0005
    MIN_ORDER_KRW: int = 5000
    CHECK_INTERVAL_SEC: int = 1
    LATE_ENTRY_PCT: float = 1.0  # ±1% of target
    ORDER_DELAY_SEC: float = 0.2  # delay between orders
    SLIPPAGE_WINDOW_DAYS: int = 30  # lookback for the daily report's slippage stats
    API_RETRY_COUNT: int = 3
    API_RETRY_DELAY: float = 1.0

    def __post_init__(self) -> None:
        """Validate config values."""
        errors = []
        if not self.symbols:
            errors.append("symbols cannot be empty")
        if self.ma_short < 1:
            errors.append(f"ma_short must be >= 1, got {self.ma_short}")
        if self.btc_ma < 1:
            errors.append(f"btc_ma must be >= 1, got {self.btc_ma}")
        if not 0 < self.noise_ratio <= 1:
            errors.append(f"noise_ratio must be in (0, 1], got {self.noise_ratio}")
        if errors:
            raise ValueError(f"Invalid config: {'; '.join(errors)}")
        if self.noise_ratio < 0.1 or self.noise_ratio > 0.9:
            log.warning(f"noise_ratio={self.noise_ratio} is extreme (recommended: 0.1–0.9)")


class JsonFormatter(logging.Formatter):
    """JSON log formatter for structured logging."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "ts": self.formatTime(record),
            "level": record.levelname,
            "msg": record.getMessage(),
            "module": record.module,
        }
        if record.exc_info and record.exc_info[0]:
            log_entry["exc"] = self.formatException(record.exc_info)
        return _json.dumps(log_entry, ensure_ascii=False)


@lru_cache(maxsize=1)
def get_config() -> Config:
    """Get cached config instance (call after load_env)."""
    symbols = tuple(s.strip() for s in os.getenv("SYMBOLS", "BTC,ETH").split(",") if s.strip())
    return Config(
        symbols=symbols,
        ma_short=int(os.getenv("MA_SHORT", "5")),
        btc_ma=int(os.getenv("BTC_MA", "20")),
        noise_ratio=float(os.getenv("NOISE_RATIO", "0.5")),
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
    )
