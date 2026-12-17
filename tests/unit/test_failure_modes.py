"""What the bot does when Upbit fails, as pyupbit actually reports it.

pyupbit swallows its own exceptions: a failed `get_balance`, `get_order` or
order call prints the exception name and returns None. Tests that make the mock
*raise* exercise a path production never takes, so these return None instead.
"""

import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
import pyupbit

from bot.account import Account
from bot.bot import KST, VBOBot
from bot.market import DailySignals, Signal
from bot.tracker import Position

ORDER_UUID = "9ca023a5-851b-4fec-9f0a-48cd83c2eaae"
CFG = MagicMock(MIN_ORDER_KRW=5000, LATE_ENTRY_PCT=1.0)


@pytest.fixture
def account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Account:
    """A real Account (tracker, logger, state file) over a fake exchange client."""
    monkeypatch.chdir(tmp_path)
    with patch("bot.account.pyupbit.Upbit"):
        acc = Account("test", "key", "secret")
    acc._api = MagicMock()
    return acc


@pytest.fixture(autouse=True)
def quiet():
    with (
        patch("bot.account.time.sleep"),
        patch("bot.account.send_telegram"),
        patch("bot.account.send_telegram_error") as err,
        patch("bot.account.get_price", return_value=50_000.0),
        patch("bot.account.get_config", return_value=CFG),
    ):
        yield err


class TestBalanceFailure:
    def test_failed_balance_call_is_not_an_empty_account(self, account: Account) -> None:
        account._api.get_balance.return_value = None
        assert account.try_balance("KRW") is None

    def test_failed_balance_calls_never_drop_a_held_position(self, account: Account) -> None:
        account.positions.add("BTC", 0.1, 50_000.0)
        account._api.get_balance.return_value = None
        for _ in range(Account.ZERO_BALANCE_RETRY_LIMIT + 1):
            assert account.sell("BTC") is False
        assert account.positions.has("BTC")


class TestOrderLookup:
    def test_order_is_read_with_the_query_in_the_url(self, account: Account) -> None:
        """Upbit answers a GET that carries its query as a body with a 403 page."""
        account._api = pyupbit.Upbit("key", "s" * 64)

        def upbit(url, *, params=None, data=None, **_):
            if data is not None or not params:
                return MagicMock(status_code=403, ok=False)
            order = {
                "state": "done",
                "paid_fee": "25",
                "trades": [{"funds": "50000", "volume": "0.5"}],
            }
            return MagicMock(status_code=200, ok=True, json=lambda: order)

        with patch("requests.get", side_effect=upbit):
            fill = account._get_fill(ORDER_UUID, fallback=90_000.0)

        assert (fill.price, fill.qty, fill.fee, fill.measured) == (100_000.0, 0.5, 25.0, True)


class TestLostBuyReply:
    def test_filled_buy_with_a_lost_reply_is_tracked(self, account: Account) -> None:
        account._api.buy_market_order.return_value = None
        account._api.get_balance.side_effect = [0.0, 0.2, 90_000.0]  # before, after, KRW
        assert account.buy("BTC", target=50_000.0, amount=10_000.0) is True
        pos = account.positions.get("BTC")
        assert pos is not None
        assert pos.quantity == 0.2

    def test_rejected_buy_is_not_retried_every_second(self, account: Account, quiet) -> None:
        account._api.buy_market_order.return_value = None
        account._api.get_balance.return_value = 0.0
        for _ in range(5):
            assert account.buy("BTC", target=50_000.0, amount=10_000.0) is False
        assert account._api.buy_market_order.call_count == 1
        quiet.assert_called_once()

    def test_lost_reply_and_unreadable_balance_is_settled_later(self, account: Account) -> None:
        account._api.buy_market_order.return_value = None
        account._api.get_balance.side_effect = [0.0, None, None, None]
        assert account.buy("BTC", target=50_000.0, amount=10_000.0) is False
        assert account.has_pending_buy("BTC")

        account._api.get_balance.side_effect = None
        account._api.get_balance.return_value = 0.2
        account.reconcile_pending_buys()
        assert account.positions.has("BTC")
        assert not account.has_pending_buy("BTC")

    def test_no_buy_without_a_baseline_balance(self, account: Account) -> None:
        account._api.get_balance.return_value = None
        assert account.buy("BTC", target=50_000.0, amount=10_000.0) is False
        account._api.buy_market_order.assert_not_called()


def _bot() -> VBOBot:
    bot = VBOBot.__new__(VBOBot)
    bot.accounts = []
    bot.signals = MagicMock()
    bot.running = True
    bot._last_report_date = None
    bot._last_tick = {}
    return bot


class TestOpeningSell:
    async def _run(self, bot: VBOBot, acc: MagicMock, ticks: int) -> None:
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=7)
        left = {"n": ticks}

        async def sleep(seconds: float) -> None:
            if seconds == 7:
                left["n"] -= 1
                bot.running = left["n"] > 0

        async def direct(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.SELL_RETRY_SEC", 0.0, create=True),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct)),
        ):
            await bot._run_account(acc)

    def _holding(self) -> tuple[MagicMock, set[str]]:
        held = {"BTC"}
        entry = (datetime.now(KST) - timedelta(days=3)).isoformat()
        acc = MagicMock()
        acc.name = "acc"
        acc.has_pending_buy.return_value = False
        acc.positions.has.side_effect = lambda s: s in held
        acc.positions.get.side_effect = lambda s: (
            Position(s, 0.1, 50_000.0, entry) if s in held else None
        )
        return acc, held

    @pytest.mark.asyncio
    async def test_failed_sell_is_retried(self) -> None:
        bot = _bot()
        bot.signals.all.return_value = {"BTC": Signal("BTC", 1e9, can_buy=False, should_sell=True)}
        acc, held = self._holding()
        outcomes = iter([False, True])

        def sell(symbol, _sig):
            ok = next(outcomes)
            if ok:
                held.discard(symbol)
            return ok

        acc.sell.side_effect = sell
        await self._run(bot, acc, ticks=4)
        assert acc.sell.call_count == 2  # failed, retried, then done for the day

    @pytest.mark.asyncio
    async def test_sells_when_the_signal_arrives_late(self) -> None:
        bot = _bot()
        other = {"ETH": Signal("ETH", 1e9, can_buy=False, should_sell=False)}
        btc = {"BTC": Signal("BTC", 1e9, can_buy=False, should_sell=True)}
        bot.signals.all.side_effect = [other, {**other, **btc}]
        acc, _ = self._holding()
        acc.sell.return_value = True
        await self._run(bot, acc, ticks=2)
        acc.sell.assert_called_once()


class TestPartialSignals:
    def test_missing_symbol_is_fetched_again(
        self, mock_upbit: MagicMock, sample_ohlcv: pd.DataFrame
    ) -> None:
        """One failed candle request at 09:00 must not cost the symbol its whole day."""
        eth_up = {"v": False}
        mock_upbit.get_ohlcv.side_effect = lambda ticker, **_: (
            None if ticker == "KRW-ETH" and not eth_up["v"] else sample_ohlcv
        )
        cfg = MagicMock(symbols=("BTC", "ETH"), ma_short=3, btc_ma=20, noise_ratio=0.5)
        signals = DailySignals()
        with (
            patch("bot.market.get_config", return_value=cfg),
            patch("bot.market.time.time") as clock,
        ):
            clock.return_value = 1000.0
            assert set(signals.all()) == {"BTC"}
            calls = mock_upbit.get_ohlcv.call_count
            clock.return_value = 1010.0
            assert set(signals.all()) == {"BTC"}
            assert mock_upbit.get_ohlcv.call_count == calls  # inside the backoff
            eth_up["v"] = True
            clock.return_value = 1040.0
            assert set(signals.all()) == {"BTC", "ETH"}

    def test_failed_retry_keeps_the_signals_already_held(self) -> None:
        btc = {"BTC": Signal("BTC", 1.0, can_buy=True, should_sell=False)}
        cfg = MagicMock(symbols=("BTC", "ETH"))
        signals = DailySignals()
        with (
            patch("bot.market.get_config", return_value=cfg),
            patch("bot.market.time.time") as clock,
            patch.object(DailySignals, "_calculate", side_effect=[btc, None]) as calc,
        ):
            clock.return_value = 1000.0
            assert signals.all() == btc
            clock.return_value = 1040.0
            assert signals.all() == btc
        assert calc.call_count == 2


class TestProcessGuards:
    @pytest.mark.asyncio
    async def test_restart_after_a_hard_kill(self, tmp_path: Path) -> None:
        """In Docker the bot is PID 1 and a restarted container keeps its hostname,
        so a PID file that survived SIGKILL names the new process itself."""
        bot = _bot()
        bot._heartbeat = AsyncMock()
        bot._daily_report_scheduler = AsyncMock()
        bot.signals.all.return_value = {}
        pid = tmp_path / ".pid"
        pid.write_text(f"box:{os.getpid()}")
        with (
            patch("bot.bot.PID_PATH", pid),
            patch("bot.bot.socket.gethostname", return_value="box"),
            patch("bot.bot.os.kill"),  # signal 0 to ourselves succeeds
            patch("bot.bot.send_telegram"),
            patch("bot.bot.send_telegram_error"),
        ):
            await bot.run()
        assert not pid.exists()

    @pytest.mark.asyncio
    async def test_heartbeat_stops_when_an_account_loop_hangs(self, tmp_path: Path) -> None:
        bot = _bot()
        bot._last_tick = {"ok": 1000.0, "hung": 100.0}
        beat = tmp_path / ".heartbeat"

        async def stop(_: float) -> None:
            bot.running = False

        with (
            patch("bot.bot.HEARTBEAT_PATH", beat),
            patch("bot.bot.time.monotonic", return_value=1001.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=stop)),
            patch("bot.bot.send_telegram_error") as err,
        ):
            await bot._heartbeat()
        assert not beat.exists()
        assert "hung" in err.call_args.args[0]
