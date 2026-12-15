"""Pytest configuration and shared fixtures."""

import os
import tempfile
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest


@pytest.fixture(autouse=True)
def no_live_flow_requests() -> Generator[MagicMock, None, None]:
    """The flow sync reads Upbit over HTTP; no test may reach the network.

    Every list answers 200 with no rows unless a test patches it itself.
    """
    resp = MagicMock(status_code=200)
    resp.json.return_value = []
    with patch("bot.performance.flow_sync.requests.get", return_value=resp) as get:
        yield get


@pytest.fixture(autouse=True)
def clean_env() -> Generator[None, None, None]:
    """Clean environment variables before and after each test."""
    # Store original env
    original_env = os.environ.copy()

    # Clear config-related env vars
    env_keys = [
        "SYMBOLS",
        "MA_SHORT",
        "BTC_MA",
        "NOISE_RATIO",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TWITTER_TRACK_ACCOUNTS",
    ]
    for key in env_keys:
        os.environ.pop(key, None)

    # Clear lru_cache for get_config
    from bot.config import get_config

    get_config.cache_clear()

    yield

    # Restore original env
    os.environ.clear()
    os.environ.update(original_env)
    get_config.cache_clear()


@pytest.fixture
def temp_dir() -> Generator[Path, None, None]:
    """Create a temporary directory for test files."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def mock_upbit() -> Generator[MagicMock, None, None]:
    """Mock pyupbit module."""
    with patch("bot.market.pyupbit") as mock:
        yield mock


@pytest.fixture
def sample_ohlcv() -> pd.DataFrame:
    """Create sample OHLCV data for testing.

    Indexed like pyupbit indexes daily candles — naive KST timestamps at 09:00,
    ending on the current trading date — so the freshness check in
    `DailySignals._calculate` sees data as current as the real thing.
    """
    from bot.market import DailySignals

    end = pd.Timestamp(DailySignals._trading_date()) + pd.Timedelta(hours=9)
    dates = pd.date_range(end=end, periods=30, freq="D")
    data = {
        "open": [100 + i for i in range(30)],
        "high": [105 + i for i in range(30)],
        "low": [95 + i for i in range(30)],
        "close": [102 + i for i in range(30)],
        "volume": [1000 + i * 10 for i in range(30)],
    }
    return pd.DataFrame(data, index=dates)


@pytest.fixture
def set_env():
    """Helper to set environment variables."""

    def _set_env(**kwargs: str) -> None:
        for key, value in kwargs.items():
            os.environ[key] = value

    return _set_env
