"""Tests for bot.logger module."""

import csv
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from bot.logger import STRATEGY_NAME, STRATEGY_VERSION, Trade, TradeLogger

BUY_KWARGS = {
    "order_id": "ord-uuid-buy-123",
    "symbol": "KRW-BTC",
    "price": 50_000_000.0,
    "qty": 0.5,
    "amount": 25_000_000.0,
    "fee": 12_500.0,
    "fee_currency": "KRW",
    "signal_data": {"target_price": 49_000_000, "current_price": 50_010_000},
    "account_balance_krw": 100_000.0,
    "position_after": {"qty": 0.5, "avg_price": 50_000_000.0},
}

SELL_KWARGS = {
    **BUY_KWARGS,
    "order_id": "ord-uuid-sell-456",
    "price": 55_000_000.0,
    "amount": 27_500_000.0,
    "fee": 13_750.0,
    "signal_data": {"entry_price": 50_000_000, "exit_price": 55_000_000},
    "position_after": {},
    "profit_pct": 10.0,
    "profit_krw": 2_500_000.0,
}


class TestTrade:
    """Tests for Trade dataclass + factories."""

    def test_buy_factory_sets_all_required_fields(self) -> None:
        with patch("bot.logger.datetime") as mock_dt:
            mock_dt.now.return_value.isoformat.return_value = "2024-03-15T00:24:53+00:00"
            mock_dt.now.return_value.strftime.return_value = "2024-03-15"

            trade = Trade.buy(**BUY_KWARGS)

        assert trade.timestamp == "2024-03-15T00:24:53+00:00"
        assert trade.date == "2024-03-15"
        assert trade.order_id == "ord-uuid-buy-123"
        assert trade.strategy_name == STRATEGY_NAME
        assert trade.strategy_version == STRATEGY_VERSION
        assert trade.symbol == "KRW-BTC"
        assert trade.side == "BUY"
        assert trade.order_type == "market"
        assert trade.price == 50_000_000.0
        assert trade.qty == 0.5
        assert trade.amount == 25_000_000.0
        assert trade.fee == 12_500.0
        assert trade.fee_currency == "KRW"
        assert json.loads(trade.signal_data) == {
            "target_price": 49_000_000,
            "current_price": 50_010_000,
        }
        assert trade.account_balance_krw == 100_000.0
        assert json.loads(trade.position_after) == {"qty": 0.5, "avg_price": 50_000_000.0}
        assert trade.profit_pct is None
        assert trade.profit_krw is None
        assert trade.is_live is True
        assert trade.notes == ""

    def test_sell_factory_populates_pnl(self) -> None:
        with patch("bot.logger.datetime") as mock_dt:
            mock_dt.now.return_value.isoformat.return_value = "2024-03-16T01:00:00+00:00"
            mock_dt.now.return_value.strftime.return_value = "2024-03-16"

            trade = Trade.sell(**SELL_KWARGS)

        assert trade.side == "SELL"
        assert trade.profit_pct == 10.0
        assert trade.profit_krw == 2_500_000.0
        assert json.loads(trade.position_after) == {}

    def test_signal_data_serialization_is_stable(self) -> None:
        """sort_keys=True means equivalent dicts produce identical strings."""
        t1 = Trade.buy(**{**BUY_KWARGS, "signal_data": {"b": 2, "a": 1}})
        t2 = Trade.buy(**{**BUY_KWARGS, "signal_data": {"a": 1, "b": 2}})
        assert t1.signal_data == t2.signal_data

    def test_notes_and_is_live_overrides(self) -> None:
        trade = Trade.buy(**BUY_KWARGS, is_live=False, notes="paper trade")
        assert trade.is_live is False
        assert trade.notes == "paper trade"


class TestTradeLogger:
    """Tests for TradeLogger class."""

    @pytest.fixture
    def logger(self, temp_dir: Path) -> TradeLogger:
        """Create logger with temp directory."""
        with patch.object(TradeLogger, "__init__", lambda self, account: None):
            tl = TradeLogger.__new__(TradeLogger)
            tl.account = "test_account"
            tl.log_dir = temp_dir / "logs" / "test_account"
            tl.log_dir.mkdir(parents=True, exist_ok=True)
            return tl

    def test_init_creates_log_dir(self, temp_dir: Path) -> None:
        expected = temp_dir / "logs" / "real_account"
        with patch("bot.logger.Path", return_value=expected):
            tl = TradeLogger("real_account")
        assert tl.log_dir == expected
        assert expected.exists()

    def test_log_creates_csv_with_full_header(self, logger: TradeLogger) -> None:
        trade = Trade.buy(**BUY_KWARGS)
        logger.log(trade)

        path = logger.log_dir / f"trades_{trade.date}.csv"
        assert path.exists()

        with path.open() as f:
            header = next(csv.reader(f))
        assert header == TradeLogger.FIELDS

    def test_log_appends_row_with_all_fields(self, logger: TradeLogger) -> None:
        trade = Trade.buy(**BUY_KWARGS)
        logger.log(trade)

        path = logger.log_dir / f"trades_{trade.date}.csv"
        with path.open() as f:
            rows = list(csv.DictReader(f))

        assert len(rows) == 1
        row = rows[0]
        assert row["side"] == "BUY"
        assert row["symbol"] == "KRW-BTC"
        assert row["order_id"] == "ord-uuid-buy-123"
        assert float(row["fee"]) == 12_500.0
        assert json.loads(row["signal_data"])["target_price"] == 49_000_000
        assert json.loads(row["position_after"])["qty"] == 0.5
        assert row["is_live"] == "True"

    def test_log_appends_multiple_trades_same_date(self, logger: TradeLogger) -> None:
        buy = Trade.buy(**BUY_KWARGS)
        sell = Trade.sell(**SELL_KWARGS)
        # Force same UTC date for both
        sell.date = buy.date

        logger.log(buy)
        logger.log(sell)

        path = logger.log_dir / f"trades_{buy.date}.csv"
        rows = list(csv.DictReader(path.open()))
        assert len(rows) == 2
        assert rows[0]["side"] == "BUY"
        assert rows[1]["side"] == "SELL"
        assert float(rows[1]["profit_pct"]) == 10.0

    def test_log_separate_files_per_date(self, logger: TradeLogger) -> None:
        a = Trade.buy(**BUY_KWARGS)
        a.date = "2024-03-15"
        b = Trade.buy(**BUY_KWARGS)
        b.date = "2024-03-16"

        logger.log(a)
        logger.log(b)

        assert (logger.log_dir / "trades_2024-03-15.csv").exists()
        assert (logger.log_dir / "trades_2024-03-16.csv").exists()

    def test_rotates_outdated_header(self, logger: TradeLogger) -> None:
        """Pre-existing CSV with old schema is rotated to .v1.csv."""
        path = logger.log_dir / "trades_2024-03-15.csv"
        old_header = ["timestamp", "date", "action", "symbol", "price", "quantity", "amount"]
        with path.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(old_header)
            w.writerow(["2024-03-15T00:00:00", "2024-03-15", "BUY", "BTC", "50000", "0.1", "5000"])

        trade = Trade.buy(**BUY_KWARGS)
        trade.date = "2024-03-15"
        logger.log(trade)

        # Old file rotated, new file holds only the new-schema row
        archived = logger.log_dir / "trades_2024-03-15.v1.csv"
        assert archived.exists()
        with archived.open() as f:
            assert next(csv.reader(f)) == old_header

        with path.open() as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 1
        assert rows[0]["order_id"] == "ord-uuid-buy-123"

    def test_rotation_does_not_clobber_existing_archive(self, logger: TradeLogger) -> None:
        """Multiple same-day restarts with old header → .v1, .v2, ..."""
        path = logger.log_dir / "trades_2024-03-15.csv"
        archive_v1 = logger.log_dir / "trades_2024-03-15.v1.csv"
        # Pre-existing v1 archive (e.g. from a previous restart)
        archive_v1.write_text("already-archived\n")

        # And a same-day file with outdated header
        with path.open("w", newline="") as f:
            csv.writer(f).writerow(["timestamp", "action", "symbol"])

        trade = Trade.buy(**BUY_KWARGS)
        trade.date = "2024-03-15"
        logger.log(trade)

        # Original v1 untouched, second archive at .v2
        assert archive_v1.read_text() == "already-archived\n"
        assert (logger.log_dir / "trades_2024-03-15.v2.csv").exists()
