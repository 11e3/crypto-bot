"""Tests for bot.account module."""

import time as py_time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bot.account import Account, Fill
from bot.tracker import Position


class TestAccount:
    """Tests for Account behavior."""

    def _make_account(self) -> Account:
        account = Account.__new__(Account)
        account.name = "test"
        account._api = MagicMock()
        account._api.get_balance.return_value = 0.0
        account.positions = MagicMock()
        account._logger = MagicMock()
        account._zero_balance_counts = {}
        account._buy_block_until = {}
        account._pending_buys = {}
        account._state_path = Path("logs/test/runtime_state.json")
        account._save_runtime_state = MagicMock()
        account._fetch_order = MagicMock()
        return account

    def test_balance_returns_float(self) -> None:
        account = self._make_account()
        account._api.get_balance.return_value = "1234.5"

        assert account.balance("KRW") == 1234.5

    def test_balance_handles_error(self) -> None:
        account = self._make_account()
        account._api.get_balance.side_effect = RuntimeError("boom")

        assert account.balance("KRW") == 0.0

    def test_buy_rejects_under_min_order(self) -> None:
        account = self._make_account()
        with patch("bot.account.get_config") as mock_cfg:
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=1000.0) is False

    def test_buy_success(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.1, 25.0, measured=True))
        # After positions.add, the bot reads back position_after — give it a real Position
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            result = account.buy("BTC", target=50000.0, amount=5000.0)

        assert result is True
        account.positions.add.assert_called_once()
        call_args = account.positions.add.call_args[0]
        assert call_args[0] == "BTC"
        assert call_args[1] == pytest.approx(0.1)
        assert call_args[2] == pytest.approx(50000.0)
        account._logger.log.assert_called_once()

    def test_buy_logs_slippage_against_quoted_price(self) -> None:
        """Fill above the pre-order quote is recorded as adverse slippage."""
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(50100.0, 0.1, 25.0, measured=True))
        account.positions.get.return_value = Position("BTC", 0.1, 50100.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is True

        trade = account._logger.log.call_args[0][0]
        assert trade.reference_price == pytest.approx(50000.0)
        assert trade.slippage_pct == pytest.approx(0.2)
        assert trade.slippage_krw == pytest.approx(10.0)

    def test_buy_alerts_on_high_slippage(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(51000.0, 0.1, 25.0, measured=True))  # +2%
        account.positions.get.return_value = Position("BTC", 0.1, 51000.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=5.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is True

        assert "High slippage" in mock_error.call_args[0][0]

    def test_buy_does_not_alert_on_normal_slippage(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(50050.0, 0.1, 25.0, measured=True))  # +0.1%
        account.positions.get.return_value = Position("BTC", 0.1, 50050.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is True

        mock_error.assert_not_called()

    def test_buy_does_not_measure_slippage_from_an_assumed_price(self) -> None:
        """Balance-delta recovery has no execution price — a 0% row would be fiction."""
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        # Exchange reports the quantity but no trade list, so price stays the quote
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.1, 25.0))
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is True

        trade = account._logger.log.call_args[0][0]
        assert trade.slippage_pct is None
        assert trade.reference_price is None

    def test_buy_handles_exception_and_reports(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.side_effect = RuntimeError("order fail")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            result = account.buy("BTC", target=50000.0, amount=5000.0)

        assert result is False
        mock_error.assert_called_once()

    def test_sell_returns_false_when_no_position(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = None
        assert account.sell("BTC") is False

    def test_sell_keeps_position_when_balance_zero(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.return_value = 0.0

        with patch("bot.account.send_telegram_error") as mock_error:
            assert account.sell("BTC") is False

        account.positions.remove.assert_not_called()
        mock_error.assert_called_once()
        assert account._zero_balance_counts.get("BTC") == 1

    def test_sell_removes_position_after_consecutive_zero_balances(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.return_value = 0.0

        with patch("bot.account.send_telegram_error"):
            assert account.sell("BTC") is False
            assert account.sell("BTC") is False
            assert account.sell("BTC") is False

        account.positions.remove.assert_called_once_with("BTC")
        assert "BTC" not in account._zero_balance_counts

    def test_sell_does_not_remove_position_when_balance_call_fails(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.side_effect = RuntimeError("balance fail")

        with patch("bot.account.send_telegram_error") as mock_error:
            assert account.sell("BTC") is False

        account.positions.remove.assert_not_called()
        mock_error.assert_called_once()

    def test_sell_liquidates_full_wallet_balance_including_manual_buys(self) -> None:
        """Should sell the full wallet balance, including any manually purchased amount."""
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.return_value = 0.5  # wallet has extra manual position
        account._api.sell_market_order.return_value = {"uuid": "order-uuid"}
        account._get_fill = MagicMock(return_value=Fill(55000.0, 0.5, 0.0, measured=True))

        with (
            patch("bot.account.get_price", return_value=55000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            result = account.sell("BTC")

        assert result is True
        account._api.sell_market_order.assert_called_once_with("KRW-BTC", 0.5)
        account.positions.remove.assert_called_once_with("BTC")

    def test_sell_always_removes_position_after_fill(self) -> None:
        """Should always remove tracked position after successful sell (no partial tracking)."""
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.5, 50000.0, "t")
        account._api.get_balance.return_value = 0.5
        account._api.sell_market_order.return_value = {"uuid": "order-uuid"}
        account._get_fill = MagicMock(return_value=Fill(55000.0, 0.5, 0.0, measured=True))

        with (
            patch("bot.account.get_price", return_value=55000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            result = account.sell("BTC")

        assert result is True
        account.positions.remove.assert_called_once_with("BTC")

    def test_sell_logs_slippage_with_adverse_sign(self) -> None:
        """Selling below the pre-order quote is adverse — positive, like an adverse buy."""
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.5, 50000.0, "t")
        account._api.get_balance.return_value = 0.5
        account._api.sell_market_order.return_value = {"uuid": "order-uuid"}
        account._get_fill = MagicMock(
            return_value=Fill(54890.0, 0.5, 0.0, measured=True)
        )  # quote was 55000

        with (
            patch("bot.account.get_price", return_value=55000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            assert account.sell("BTC") is True

        trade = account._logger.log.call_args[0][0]
        assert trade.reference_price == pytest.approx(55000.0)
        assert trade.slippage_pct == pytest.approx(0.2)
        assert trade.slippage_krw == pytest.approx(55.0)

    def test_sell_does_not_measure_slippage_without_a_quote(self) -> None:
        """With no price quote, entry_price stands in for valuation — it is not a reference."""
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.5, 50000.0, "t")
        account._api.get_balance.return_value = 0.5
        account._api.sell_market_order.return_value = {"uuid": "order-uuid"}
        account._get_fill = MagicMock(return_value=Fill(54890.0, 0.5, 0.0, measured=True))

        with (
            patch("bot.account.get_price", return_value=None),  # quote fetch failed
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            assert account.sell("BTC") is True

        trade = account._logger.log.call_args[0][0]
        assert trade.slippage_pct is None  # not a fabricated +9.8% vs entry price
        mock_error.assert_not_called()  # and therefore no bogus high-slippage alert

    def test_sell_removes_dust_position_without_trading(self) -> None:
        """Should remove position and return False when balance is dust (< DUST_THRESHOLD_KRW)."""
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.00000001, 50000.0, "t")
        account._api.get_balance.return_value = 0.00000001  # ~1.3 KRW at 130M KRW/BTC

        with patch("bot.account.get_price", return_value=130_000_000.0):
            result = account.sell("BTC")

        assert result is False
        account.positions.remove.assert_called_once_with("BTC")
        account._api.sell_market_order.assert_not_called()

    def test_sell_handles_exception_and_reports(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.return_value = 0.1
        account._api.sell_market_order.side_effect = RuntimeError("sell fail")

        with (
            patch("bot.account.get_price", return_value=55000.0),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            result = account.sell("BTC")

        assert result is False
        mock_error.assert_called_once()

    def test_init_wires_dependencies(self) -> None:
        with (
            patch("bot.account.pyupbit.Upbit") as mock_upbit,
            patch("bot.account.PositionTracker") as mock_tracker,
            patch("bot.account.TradeLogger") as mock_logger,
        ):
            account = Account("acc", "key", "secret")

        mock_upbit.assert_called_once_with("key", "secret")
        mock_tracker.assert_called_once_with("acc")
        mock_logger.assert_called_once_with("acc")
        assert account.name == "acc"

    def test_get_fill_uses_trade_list_when_done(self) -> None:
        account = self._make_account()
        account._fetch_order.return_value = {
            "state": "done",
            "trades": [{"funds": "10000", "volume": "0.2"}],
        }

        fill = account._get_fill("uuid", 50000.0)

        assert fill.qty == 0.2
        assert fill.price == 50000.0
        assert fill.measured is True  # execution average from the exchange

    def test_get_fill_keeps_the_quote_when_the_order_has_no_trades(self) -> None:
        """Upbit's `price` is the KRW order amount on a market buy, not a unit price."""
        account = self._make_account()
        # Order must be terminal (done/cancel) to return fill data
        account._fetch_order.return_value = {
            "state": "done",
            "price": "5000",  # KRW spent, not a per-coin price
            "executed_volume": "0.1",
        }

        fill = account._get_fill("uuid", 50000.0)

        assert fill.price == 50000.0  # the quote, not Upbit's "price" field
        assert fill.qty == 0.1
        assert fill.measured is False  # no execution price to measure against

    def test_get_fill_returns_fallback_for_non_terminal_order(self) -> None:
        account = self._make_account()
        # Non-terminal order should not return partial fill data
        account._fetch_order.return_value = {
            "state": "wait",
            "price": "51000",
            "executed_volume": "0.05",
        }

        fill = account._get_fill("uuid", 50000.0)

        assert fill.price == 50000.0  # fallback
        assert fill.qty == 0.0  # no fill reported until terminal
        assert fill.measured is False

    def test_get_fill_returns_fallback_on_error(self) -> None:
        account = self._make_account()
        account._fetch_order.side_effect = RuntimeError("boom")

        fill = account._get_fill("uuid", 50000.0)

        assert fill.price == 50000.0
        assert fill.qty == 0.0
        assert fill.measured is False

    def test_buy_returns_false_when_no_current_price(self) -> None:
        account = self._make_account()
        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=None),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False

    def test_buy_returns_false_on_late_entry(self) -> None:
        account = self._make_account()
        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=52000.0),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False

    def test_buy_returns_false_when_order_fails(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = None
        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False

    def test_buy_returns_false_when_fill_unavailable(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.0, 0.0))
        account._get_balance_value = MagicMock(side_effect=[0.0, 0.0])
        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram_error") as mock_error,
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False
        mock_error.assert_called_once()
        assert account._buy_block_until.get("BTC", 0.0) > 0.0
        assert account._pending_buys["BTC"]["uuid"] == "buy-uuid"

    def test_buy_blocked_during_cooldown(self) -> None:
        account = self._make_account()
        account._buy_block_until["BTC"] = 2000.0

        with (
            patch("bot.account.time.time", return_value=1000.0),
            patch("bot.account.get_config") as mock_cfg,
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False

        account._api.buy_market_order.assert_not_called()

    def test_buy_blocked_when_pending_exists(self) -> None:
        account = self._make_account()
        account._pending_buys["BTC"] = {
            "uuid": "u",
            "amount": 5000.0,
            "fallback_price": 50000.0,
            "pre_qty": 0.0,
            "created_at": 1000.0,
        }
        with patch("bot.account.get_config") as mock_cfg:
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            assert account.buy("BTC", target=50000.0, amount=5000.0) is False
        account._api.buy_market_order.assert_not_called()

    def test_reconcile_pending_buy_creates_position(self) -> None:
        account = self._make_account()
        account._pending_buys["BTC"] = {
            "uuid": "u-1",
            "amount": 5000.0,
            "fallback_price": 50000.0,
            "pre_qty": 0.0,
            "created_at": 1000.0,
        }
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.1, 0.0, measured=True))
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")

        with patch("bot.account.send_telegram"):
            account.reconcile_pending_buys()

        account.positions.add.assert_called_once_with("BTC", 0.1, 50000.0)
        assert "BTC" not in account._pending_buys
        trade = account._logger.log.call_args[0][0]
        assert trade.amount == pytest.approx(5000.0)

    def test_reconcile_pending_buy_logs_filled_amount(self) -> None:
        account = self._make_account()
        account._pending_buys["BTC"] = {
            "uuid": "u-2",
            "amount": 5000.0,
            "fallback_price": 50000.0,
            "pre_qty": 0.0,
            "created_at": 1000.0,
        }
        account._get_fill = MagicMock(return_value=Fill(55000.0, 0.05, 0.0, measured=True))
        account.positions.get.return_value = Position("BTC", 0.05, 55000.0, "t")

        with patch("bot.account.send_telegram"):
            account.reconcile_pending_buys()

        trade = account._logger.log.call_args[0][0]
        assert trade.amount == pytest.approx(2750.0)

    def test_reconcile_pending_buy_expires_and_clears_block(self) -> None:
        account = self._make_account()
        account._pending_buys["BTC"] = {
            "uuid": "u-3",
            "amount": 5000.0,
            "fallback_price": 50000.0,
            "pre_qty": 0.0,
            "created_at": 0.0,
        }
        account._buy_block_until["BTC"] = 9999.0
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.0, 0.0))
        account._is_order_closed_without_fill = MagicMock(return_value=False)

        with patch("bot.account.send_telegram_error") as mock_error:
            account.reconcile_pending_buys()

        assert "BTC" not in account._pending_buys
        assert "BTC" not in account._buy_block_until
        mock_error.assert_called_once()

    def test_reconcile_pending_buy_clears_when_order_closed_without_fill(self) -> None:
        account = self._make_account()
        account._pending_buys["BTC"] = {
            "uuid": "u-4",
            "amount": 5000.0,
            "fallback_price": 50000.0,
            "pre_qty": 0.0,
            "created_at": py_time.time(),
        }
        account._buy_block_until["BTC"] = 9999.0
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.0, 0.0))
        account._is_order_closed_without_fill = MagicMock(return_value=True)

        with patch("bot.account.send_telegram_error") as mock_error:
            account.reconcile_pending_buys()

        assert "BTC" not in account._pending_buys
        assert "BTC" not in account._buy_block_until
        mock_error.assert_called_once()

    def test_buy_fallback_uses_balance_delta_not_total_balance(self) -> None:
        account = self._make_account()
        account._api.buy_market_order.return_value = {"uuid": "buy-uuid"}
        account._get_fill = MagicMock(return_value=Fill(50000.0, 0.0, 0.0))
        # Side effects in order: pre-buy qty, post-buy qty (delta calc), post-trade KRW for log row
        account._get_balance_value = MagicMock(side_effect=[0.4, 0.5, 100_000.0])
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")

        with (
            patch("bot.account.get_config") as mock_cfg,
            patch("bot.account.get_price", return_value=50000.0),
            patch("bot.account.time.sleep"),
            patch("bot.account.send_telegram"),
        ):
            mock_cfg.return_value = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)
            result = account.buy("BTC", target=50000.0, amount=5000.0)

        assert result is True
        account.positions.add.assert_called_once()
        call_args = account.positions.add.call_args[0]
        assert call_args[0] == "BTC"
        assert call_args[1] == pytest.approx(0.1)
        assert call_args[2] == pytest.approx(50000.0)

    def test_sell_returns_false_when_tracked_qty_zero(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.0, 50000.0, "t")
        account._api.get_balance.return_value = 0.5
        with patch("bot.account.get_price", return_value=55000.0):
            assert account.sell("BTC") is False

    def test_sell_returns_false_when_order_fails(self) -> None:
        account = self._make_account()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, "t")
        account._api.get_balance.return_value = 0.1
        account._api.sell_market_order.return_value = None
        with patch("bot.account.get_price", return_value=55000.0):
            assert account.sell("BTC") is False
