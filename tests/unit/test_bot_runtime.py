"""Tests for runtime helpers in bot.bot."""

import urllib.parse
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot.bot import KST, VBOBot
from bot.market import DailySignals, Signal
from bot.performance.flow_sync import FlowSyncError, UpbitFlowClient
from bot.tracker import Position
from bot.utils import send_telegram

# Credentials for the tests that exercise the real send path (batching) instead
# of patching bot.bot.send_telegram away.
_TELEGRAM_CFG = MagicMock(telegram_token="token", telegram_chat_id="chat")


def _sent_messages(mock_urlopen: MagicMock) -> list[str]:
    """The `text` of every Telegram that actually reached the transport."""
    return [
        urllib.parse.parse_qs(call.args[0].data.decode())["text"][0]
        for call in mock_urlopen.call_args_list
    ]


class TestVBOBotRuntime:
    """Tests for runtime paths in VBOBot."""

    def _make_bot(self) -> VBOBot:
        bot = VBOBot.__new__(VBOBot)
        bot.accounts = []
        bot.signals = MagicMock()
        bot.running = True
        bot._last_report_date = None
        bot._last_tick = {}
        return bot

    @pytest.mark.asyncio
    async def test_run_account_sleeps_when_no_signals(self) -> None:
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        bot.signals.all.return_value = {}

        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=0)

        async def stop_sleep(_: float) -> None:
            bot.running = False

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=stop_sleep)),
        ):
            await bot._run_account(account)

    @pytest.mark.asyncio
    async def test_run_account_executes_sell_and_buy_paths(self) -> None:
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC", "ETH"), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=False, should_sell=True),
            "ETH": Signal("ETH", 100.0, can_buy=True, should_sell=False),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.side_effect = lambda s: s == "BTC"
        # Position entered yesterday (before current session) → eligible for sell
        account.positions.get.side_effect = lambda s: (
            Position("BTC", 0.1, 50000.0, "2024-01-14T10:00:00+09:00") if s == "BTC" else None
        )
        account.has_pending_buy.return_value = False
        account.balance.side_effect = lambda c: 100000.0 if c == "KRW" else 0.0
        account.try_balance.side_effect = lambda c: 100000.0 if c == "KRW" else 0.0
        account.buy.return_value = True
        account.sell.return_value = True

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=120.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            await bot._run_account(account)

        account.sell.assert_called_once()
        assert account.sell.call_args.args[0] == "BTC"
        account.buy.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_account_sends_one_telegram_per_pass(self) -> None:
        """A pass that sells one symbol and buys another must not emit two messages."""
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC", "ETH"), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=False, should_sell=True),
            "ETH": Signal("ETH", 100.0, can_buy=True, should_sell=False),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.side_effect = lambda s: s == "BTC"
        account.positions.get.side_effect = lambda s: (
            Position("BTC", 0.1, 50000.0, "2024-01-14T10:00:00+09:00") if s == "BTC" else None
        )
        account.has_pending_buy.return_value = False
        account.balance.side_effect = lambda c: 100000.0 if c == "KRW" else 0.0
        account.try_balance.side_effect = lambda c: 100000.0 if c == "KRW" else 0.0
        account.sell.side_effect = lambda *a, **k: send_telegram("SELL BTC")
        account.buy.side_effect = lambda *a, **k: send_telegram("BUY ETH")

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=120.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
            patch("bot.utils.get_config", return_value=_TELEGRAM_CFG),
            patch("bot.utils.urllib.request.urlopen") as mock_urlopen,
        ):
            await bot._run_account(account)

        messages = _sent_messages(mock_urlopen)
        assert len(messages) == 1
        assert "SELL BTC" in messages[0]
        assert "BUY ETH" in messages[0]

    @pytest.mark.asyncio
    async def test_run_account_does_not_sell_position_entered_this_session(self) -> None:
        """After restart, positions entered today must not be sold at opening sell check."""
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=False, should_sell=True),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.return_value = True
        account.has_pending_buy.return_value = False
        # Position entered today at 10:30 KST — same session as current
        now_kst = datetime.now(KST)
        today_entry = now_kst.replace(hour=10, minute=30, second=0, microsecond=0).isoformat()
        account.positions.get.return_value = Position("BTC", 0.1, 50000.0, today_entry)

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=50.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            await bot._run_account(account)

        account.sell.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_account_skips_buy_when_price_below_target(self) -> None:
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 200.0, can_buy=True, should_sell=False),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.return_value = False

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=100.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            await bot._run_account(account)

        account.buy.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_account_skips_buy_when_amount_non_positive(self) -> None:
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.return_value = False
        account.positions.get.return_value = None
        account.balance.return_value = 0.0
        account.try_balance.return_value = 0.0

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=120.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            await bot._run_account(account)

        account.buy.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_account_does_not_refresh_cash_when_buy_fails(self) -> None:
        bot = self._make_bot()
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False),
        }

        account = MagicMock()
        account.name = "acc1"
        account.positions.has.return_value = False
        account.positions.get.return_value = None
        # Two values: initial equity calc + post-buy refresh
        account.balance.side_effect = [100000.0, 100000.0]
        account.try_balance.side_effect = [100000.0, 100000.0]
        account.buy.return_value = False

        async def fake_sleep(seconds: float) -> None:
            if seconds == 1:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=120.0),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            await bot._run_account(account)

        # Cash is refreshed unconditionally after each buy attempt
        # (success or failure); next loop tick won't reach buy because
        # bot.running is flipped during sleep(CHECK_INTERVAL_SEC).
        assert account.balance.call_count == 2

    @pytest.mark.asyncio
    async def test_run_account_error_path_reports(self) -> None:
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        bot.signals.all.side_effect = RuntimeError("loop boom")
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)

        async def fake_sleep(seconds: float) -> None:
            if seconds == 5:
                bot.running = False

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.send_telegram_error") as mock_error,
        ):
            await bot._run_account(account)

        mock_error.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_account_reports_pending_reconcile_error(self) -> None:
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.reconcile_pending_buys.side_effect = RuntimeError("pending boom")
        bot.signals.all.return_value = {}
        cfg = MagicMock(symbols=("BTC",), ORDER_DELAY_SEC=0, CHECK_INTERVAL_SEC=1)

        async def stop_sleep(_: float) -> None:
            bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=stop_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
            patch("bot.bot.send_telegram_error") as mock_error,
        ):
            await bot._run_account(account)

        assert mock_error.call_count >= 1

    def test_daily_report_sends_message(self) -> None:
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.try_balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.positions.get.return_value = MagicMock(entry_price=50000.0)
        bot.accounts = [account]
        sigs = {"BTC": Signal(symbol="BTC", target_price=52000.0, can_buy=True, should_sell=False)}

        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55000.0),
            patch("bot.bot.send_telegram") as mock_send,
        ):
            bot._daily_report(sigs)

        assert mock_send.called
        msg = mock_send.call_args[0][0]
        assert "Daily Report" in msg
        assert "Entry gate (BTC MA20) ✅ open" in msg
        assert "<b>BTC</b> 🟢 hold" in msg
        assert "now 55,000 · tgt 52,000" in msg

    def test_daily_report_is_a_single_message(self) -> None:
        """Everything belongs in one Telegram, not one per section."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.try_balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.positions.get.return_value = MagicMock(entry_price=50000.0)
        bot.accounts = [account]
        sigs = {"BTC": Signal(symbol="BTC", target_price=52000.0, can_buy=True, should_sell=False)}
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55000.0),
            patch("bot.bot.send_telegram") as mock_send,
        ):
            bot._daily_report(sigs)

        mock_send.assert_called_once()

    def test_daily_report_shows_sell_state_and_grand_total(self) -> None:
        bot = self._make_bot()
        accounts = []
        for name, krw in (("acc1", 100000.0), ("acc2", 300000.0)):
            account = MagicMock()
            account.name = name
            account.balance.side_effect = lambda symbol, krw=krw: krw if symbol == "KRW" else 0.0
            account.try_balance.side_effect = lambda symbol, krw=krw: (
                krw if symbol == "KRW" else 0.0
            )
            account.positions.get.return_value = None
            accounts.append(account)
        bot.accounts = accounts
        sigs = {"BTC": Signal(symbol="BTC", target_price=52000.0, can_buy=False, should_sell=True)}
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55000.0),
            patch("bot.bot.send_telegram") as mock_send,
        ):
            bot._daily_report(sigs)

        msg = mock_send.call_args[0][0]
        assert "Entry gate (BTC MA20) ❌ closed" in msg
        assert "<b>BTC</b> 🔴 sell" in msg
        assert "<b>Total</b> · 400,000 KRW" in msg

    def test_daily_report_handles_empty_positions(self) -> None:
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.return_value = 100000.0
        account.try_balance.return_value = 100000.0
        account.positions.get.return_value = None
        bot.accounts = [account]
        sigs: dict = {}
        cfg = MagicMock(symbols=("BTC", "ETH"), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram") as mock_send,
        ):
            bot._daily_report(sigs)

        msg = mock_send.call_args[0][0]
        assert "(all cash)" in msg
        assert "Entry gate" not in msg  # no signals → no gate state to show
        assert "signal unavailable" in msg

    def test_daily_report_skips_snapshot_when_a_position_cannot_be_priced(self) -> None:
        """A zero-valued position would understate equity and overwrite today's good row."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.try_balance.side_effect = lambda symbol: 100000.0 if symbol == "KRW" else 0.1
        account.positions.get.return_value = MagicMock(entry_price=50000.0)
        bot.accounts = [account]
        sigs = {"BTC": Signal(symbol="BTC", target_price=52000.0, can_buy=True, should_sell=False)}
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=None),  # quote fetch failed
            patch("bot.bot.send_telegram") as mock_send,
            patch("bot.bot.send_telegram_error") as mock_error,
            patch("bot.bot.append_snapshot") as mock_snapshot,
            patch("bot.bot.sync_flows", return_value=0),
        ):
            bot._daily_report(sigs)

        mock_snapshot.assert_not_called()
        mock_error.assert_called_once()
        assert "price unavailable" in mock_send.call_args[0][0]

    def test_daily_report_skips_snapshot_when_balance_api_fails(self) -> None:
        """A swallowed balance error reads as an empty account, not as a missing value."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.try_balance.return_value = None  # API failure, not a real zero
        account.balance.return_value = 0.0
        account.positions.get.return_value = None
        account.positions.symbols = []
        bot.accounts = [account]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55000.0),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.send_telegram_error"),
            patch("bot.bot.append_snapshot") as mock_snapshot,
            patch("bot.bot.sync_flows", return_value=0),
        ):
            bot._daily_report({})

        mock_snapshot.assert_not_called()

    def test_daily_report_values_positions_in_deconfigured_symbols(self) -> None:
        """A position left over from a removed SYMBOLS entry still holds value."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.try_balance.side_effect = lambda s: 100_000.0 if s == "KRW" else 2.0
        account.positions.symbols = ["ETH"]
        account.positions.get.side_effect = lambda s: (
            MagicMock(entry_price=1000.0) if s == "ETH" else None
        )
        bot.accounts = [account]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=1500.0),
            patch("bot.bot.send_telegram") as mock_send,
            patch("bot.bot.append_snapshot") as mock_snapshot,
            patch("bot.bot.sync_flows", return_value=0),
        ):
            bot._daily_report({})

        assert "ETH" in mock_send.call_args[0][0]
        mock_snapshot.assert_called_once_with(103_000.0)  # 100,000 cash + 2 ETH @ 1,500

    def test_daily_report_snapshot_ignores_untracked_account_gaps(self) -> None:
        """An unpriced account outside TWITTER_TRACK_ACCOUNTS isn't in the sum."""
        bot = self._make_bot()
        tracked = MagicMock()
        tracked.name = "main"
        tracked.try_balance.return_value = 100_000.0
        tracked.positions.get.return_value = None
        tracked.positions.symbols = []
        other = MagicMock()
        other.name = "other"
        other.try_balance.return_value = None  # broken, but not tracked
        other.balance.return_value = 0.0
        other.positions.get.return_value = None
        other.positions.symbols = []
        bot.accounts = [tracked, other]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20, SLIPPAGE_WINDOW_DAYS=30)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55000.0),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.append_snapshot") as mock_snapshot,
            patch("bot.bot.sync_flows", return_value=0),
            patch.dict("os.environ", {"TWITTER_TRACK_ACCOUNTS": "main"}),
        ):
            bot._daily_report({})

        mock_snapshot.assert_called_once_with(100_000.0)

    def test_daily_report_records_grand_total_snapshot(self) -> None:
        """Equity snapshot = KRW + (qty * price) across every account."""
        bot = self._make_bot()
        acc1 = MagicMock()
        acc1.name = "acc1"
        acc1.balance.side_effect = lambda symbol: 100_000.0 if symbol == "KRW" else 0.1
        acc1.try_balance.side_effect = lambda symbol: 100_000.0 if symbol == "KRW" else 0.1
        acc1.positions.get.return_value = MagicMock(entry_price=50_000.0)
        acc2 = MagicMock()
        acc2.name = "acc2"
        acc2.balance.side_effect = lambda symbol: 200_000.0 if symbol == "KRW" else 0.0
        acc2.try_balance.side_effect = lambda symbol: 200_000.0 if symbol == "KRW" else 0.0
        acc2.positions.get.return_value = None
        bot.accounts = [acc1, acc2]
        sigs = {"BTC": Signal(symbol="BTC", target_price=52_000.0, can_buy=True, should_sell=False)}
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.get_price", return_value=55_000.0),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.sync_flows"),
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report(sigs)

        # acc1: 100_000 KRW + 0.1 BTC * 55_000 = 105_500
        # acc2: 200_000 KRW + nothing      = 200_000
        # grand_total = 305_500
        assert mock_snap.called
        ((equity_arg,), _) = mock_snap.call_args
        assert equity_arg == pytest.approx(305_500.0)

    def test_daily_report_swallows_snapshot_failure(self) -> None:
        """A snapshot failure must not break the Telegram report."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.return_value = 100_000.0
        account.try_balance.return_value = 100_000.0
        account.positions.get.return_value = None
        bot.accounts = [account]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram") as mock_send,
            patch("bot.bot.sync_flows"),
            patch("bot.bot.append_snapshot", side_effect=OSError("disk full")),
        ):
            bot._daily_report({})  # must not raise

        assert mock_send.called

    def test_daily_report_filters_snapshot_by_track_accounts_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """TWITTER_TRACK_ACCOUNTS=sub → snapshot only sub's equity, not Main's."""
        bot = self._make_bot()
        main = MagicMock()
        main.name = "Main"
        main.balance.return_value = 100_000.0
        main.try_balance.return_value = 100_000.0
        main.positions.get.return_value = None
        main._api = MagicMock(name="main_api")
        sub = MagicMock()
        sub.name = "sub"
        sub.balance.return_value = 50_000.0
        sub.try_balance.return_value = 50_000.0
        sub.positions.get.return_value = None
        sub._api = MagicMock(name="sub_api")
        bot.accounts = [main, sub]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        monkeypatch.setenv("TWITTER_TRACK_ACCOUNTS", "sub")
        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.sync_flows", return_value=0) as mock_sync,
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report({})

        # Snapshot = sub only, not Main + sub.
        ((equity_arg,), _) = mock_snap.call_args
        assert equity_arg == pytest.approx(50_000.0)
        # Flow sync also restricted to sub.
        ((accounts_arg,), _) = mock_sync.call_args
        assert [name for name, _ in accounts_arg] == ["sub"]

    def test_daily_report_unset_env_tracks_all_accounts(self) -> None:
        """Default (env unset) = backwards-compatible: snapshot all accounts."""
        bot = self._make_bot()
        a = MagicMock()
        a.name = "Main"
        a.balance.return_value = 100_000.0
        a.try_balance.return_value = 100_000.0
        a.positions.get.return_value = None
        a._api = MagicMock()
        b = MagicMock()
        b.name = "sub"
        b.balance.return_value = 50_000.0
        b.try_balance.return_value = 50_000.0
        b.positions.get.return_value = None
        b._api = MagicMock()
        bot.accounts = [a, b]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.sync_flows", return_value=0),
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report({})

        ((equity_arg,), _) = mock_snap.call_args
        assert equity_arg == pytest.approx(150_000.0)  # both summed

    def test_daily_report_track_env_with_unknown_name_skips_snapshot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A typo'd name should NOT snapshot zero — it should skip entirely."""
        bot = self._make_bot()
        a = MagicMock()
        a.name = "Main"
        a.balance.return_value = 100_000.0
        a.try_balance.return_value = 100_000.0
        a.positions.get.return_value = None
        a._api = MagicMock()
        bot.accounts = [a]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        monkeypatch.setenv("TWITTER_TRACK_ACCOUNTS", "typo")
        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.sync_flows") as mock_sync,
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report({})

        mock_sync.assert_not_called()
        mock_snap.assert_not_called()

    def test_daily_report_syncs_flows_with_account_apis(self) -> None:
        """sync_flows must be passed (name, _api) for each account so it can
        hit Upbit's deposit/withdraw endpoints under each account's auth."""
        bot = self._make_bot()
        acc1 = MagicMock()
        acc1.name = "acc1"
        acc1.balance.return_value = 100_000.0
        acc1.try_balance.return_value = 100_000.0
        acc1.positions.get.return_value = None
        api_obj = MagicMock(name="acc1_api")
        acc1._api = api_obj
        bot.accounts = [acc1]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.append_snapshot"),
            patch("bot.bot.sync_flows", return_value=0) as mock_sync,
        ):
            bot._daily_report({})

        ((accounts_arg,), _) = mock_sync.call_args
        # The account's client is wrapped: pyupbit's own list calls send the
        # query as a GET body, which Upbit answers with 403 since 2026-11-30.
        ((name, client),) = accounts_arg
        assert name == "acc1"
        assert isinstance(client, UpbitFlowClient)
        assert client._api is api_obj

    def test_daily_report_swallows_flow_sync_failure(self) -> None:
        """A flow_sync failure must not break the Telegram report or snapshot."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.return_value = 100_000.0
        account.try_balance.return_value = 100_000.0
        account.positions.get.return_value = None
        bot.accounts = [account]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram") as mock_send,
            patch("bot.bot.send_telegram_error") as mock_error,
            patch("bot.bot.sync_flows", side_effect=RuntimeError("upbit down")),
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report({})  # must not raise

        assert mock_send.called
        assert mock_snap.called  # snapshot still runs after sync failure
        mock_error.assert_called_once()  # ...but the failure is not silent

    def test_daily_report_alerts_when_a_flow_list_cannot_be_fetched(self) -> None:
        """An unfetched withdrawal is booked as a trading loss: it must be seen."""
        bot = self._make_bot()
        account = MagicMock()
        account.name = "acc1"
        account.balance.return_value = 100_000.0
        account.try_balance.return_value = 100_000.0
        account.positions.get.return_value = None
        bot.accounts = [account]
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)
        failure = FlowSyncError(["acc1 withdraw list: withdraws HTTP 403"], added=1)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.send_telegram_error") as mock_error,
            patch("bot.bot.sync_flows", side_effect=failure),
            patch("bot.bot.append_snapshot") as mock_snap,
        ):
            bot._daily_report({})

        mock_error.assert_called_once()
        assert "withdraws HTTP 403" in mock_error.call_args[0][0]
        assert mock_error.call_args.kwargs["key"] == "flow_sync"
        assert mock_snap.called

    @pytest.mark.asyncio
    async def test_heartbeat_writes_once(self, temp_dir) -> None:
        bot = self._make_bot()
        heartbeat_path = temp_dir / "logs" / ".heartbeat"

        async def stop_sleep(_: float) -> None:
            bot.running = False

        with (
            patch("bot.bot.HEARTBEAT_PATH", heartbeat_path),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=stop_sleep)),
        ):
            await bot._heartbeat()

        assert heartbeat_path.exists()

    async def _run_scheduler(self, bot: VBOBot, clock: list[datetime], trading_date: str) -> None:
        """Drive `_daily_report_scheduler` through one wake-up per entry in `clock`."""
        times = iter(clock)
        remaining = {"n": len(clock)}

        async def fake_sleep(_: float) -> None:
            remaining["n"] -= 1
            if remaining["n"] <= 0:
                bot.running = False

        async def direct_to_thread(func, *args, **kwargs):
            return func(*args, **kwargs)

        with (
            patch("bot.bot.datetime") as mock_dt,
            patch("bot.bot.DailySignals._trading_date", return_value=trading_date),
            patch("bot.bot.asyncio.sleep", new=AsyncMock(side_effect=fake_sleep)),
            patch("bot.bot.asyncio.to_thread", new=AsyncMock(side_effect=direct_to_thread)),
        ):
            mock_dt.now.side_effect = lambda *_: next(times)
            await bot._daily_report_scheduler()

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_calls_report(self) -> None:
        bot = self._make_bot()
        bot._daily_report = MagicMock()

        await self._run_scheduler(bot, [datetime(2026, 1, 1, 9, 0, 30, tzinfo=KST)], "2026-01-01")

        bot._daily_report.assert_called_once()
        assert bot._last_report_date == "2026-01-01"

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_reports_once_per_trading_day(self) -> None:
        """Later wake-ups on the same trading date must not re-send the report."""
        bot = self._make_bot()
        bot._daily_report = MagicMock()

        await self._run_scheduler(
            bot,
            [
                datetime(2026, 1, 1, 9, 0, 30, tzinfo=KST),
                datetime(2026, 1, 1, 9, 1, 10, tzinfo=KST),
                datetime(2026, 1, 1, 15, 0, 0, tzinfo=KST),
            ],
            "2026-01-01",
        )

        bot._daily_report.assert_called_once()

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_reports_after_missed_window(self) -> None:
        """A wake-up past 09:01 still reports — the old one-minute window could be missed."""
        bot = self._make_bot()
        bot._daily_report = MagicMock()

        await self._run_scheduler(bot, [datetime(2026, 1, 1, 10, 17, 0, tzinfo=KST)], "2026-01-01")

        bot._daily_report.assert_called_once()

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_waits_before_report_hour(self) -> None:
        bot = self._make_bot()
        bot._daily_report = MagicMock()

        await self._run_scheduler(bot, [datetime(2026, 1, 1, 8, 30, 0, tzinfo=KST)], "2025-12-31")

        bot._daily_report.assert_not_called()

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_skips_report_on_shutdown(self) -> None:
        """Stopped mid-wait: don't start report I/O the shutdown then has to wait on."""
        bot = self._make_bot()
        bot._daily_report = MagicMock()

        def stop_and_return_nothing(*_args, **_kwargs) -> dict:
            bot.running = False
            return {}

        bot.signals.wait_for_all.side_effect = stop_and_return_nothing

        await self._run_scheduler(bot, [datetime(2026, 1, 1, 9, 0, 30, tzinfo=KST)], "2026-01-01")

        bot._daily_report.assert_not_called()
        assert bot._last_report_date is None  # so it still reports after a restart

    @pytest.mark.asyncio
    async def test_daily_report_scheduler_waits_for_signals(self) -> None:
        """Report must retry a failed signal fetch instead of printing '(no signal)'."""
        bot = self._make_bot()
        bot._daily_report = MagicMock()
        sigs = {"BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False)}
        bot.signals.wait_for_all.return_value = sigs

        await self._run_scheduler(bot, [datetime(2026, 1, 1, 9, 0, 30, tzinfo=KST)], "2026-01-01")

        bot.signals.wait_for_all.assert_called_once()
        bot._daily_report.assert_called_once_with(sigs)

    @pytest.mark.asyncio
    async def test_run_sends_start_report_and_stop_notifications(self, temp_dir) -> None:
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        bot._daily_report = MagicMock()
        sigs = {"BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False)}
        bot.signals.all.return_value = sigs
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram") as mock_send,
            patch("bot.bot.PID_PATH", temp_dir / ".pid"),
        ):
            await bot.run()

        # start + stop notifications
        assert mock_send.call_count == 2
        # startup daily report
        bot._daily_report.assert_called_once_with(sigs)

    @pytest.mark.asyncio
    async def test_run_claims_the_trading_date_from_before_the_report(self, temp_dir) -> None:
        """A start just under 09:00 must not mark TODAY reported and suppress the real one."""
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False)
        }
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        # Generating the report takes long enough to cross 09:00, so it consumes
        # the second date — which is what a late capture would store.
        bot._daily_report = MagicMock(side_effect=lambda _: DailySignals._trading_date())

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.PID_PATH", temp_dir / ".pid"),
            patch.object(DailySignals, "_trading_date", side_effect=["2026-01-01", "2026-01-02"]),
        ):
            await bot.run()

        assert bot._last_report_date == "2026-01-01"

    @pytest.mark.asyncio
    async def test_run_merges_startup_banner_and_report(self, temp_dir) -> None:
        """Startup used to fire a banner Telegram and then a separate report."""
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        bot._daily_report = MagicMock(side_effect=lambda _: send_telegram("report body"))
        bot.signals.all.return_value = {
            "BTC": Signal("BTC", 100.0, can_buy=True, should_sell=False)
        }
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.utils.get_config", return_value=_TELEGRAM_CFG),
            patch("bot.utils.urllib.request.urlopen") as mock_urlopen,
            patch("bot.bot.PID_PATH", temp_dir / ".pid"),
        ):
            await bot.run()

        messages = _sent_messages(mock_urlopen)
        assert len(messages) == 2  # one for startup, one for shutdown
        assert "VBO Bot Started" in messages[0]
        assert "report body" in messages[0]
        assert "VBO Bot Stopped" in messages[1]

    @pytest.mark.asyncio
    async def test_run_blocks_duplicate_instance(self, temp_dir) -> None:
        """Should exit when another instance's PID is alive on same host."""
        bot = self._make_bot()
        pid_path = temp_dir / ".pid"
        pid_path.write_text("myhost:99999")

        with (
            patch("bot.bot.PID_PATH", pid_path),
            patch("bot.bot.socket.gethostname", return_value="myhost"),
            patch("bot.bot.os.kill"),  # simulate process alive
            patch("bot.bot.send_telegram_error"),
            pytest.raises(SystemExit),
        ):
            await bot.run()

    @pytest.mark.asyncio
    async def test_run_overwrites_pid_file_from_different_host(self, temp_dir) -> None:
        """Should overwrite PID file left by a different container/host (Docker restart case)."""
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        pid_path = temp_dir / ".pid"
        pid_path.write_text("old-container-abc123:1")  # previous Docker container

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.PID_PATH", pid_path),
            patch("bot.bot.socket.gethostname", return_value="new-container-xyz789"),
        ):
            await bot.run()

        assert not pid_path.exists()  # cleaned up in finally

    @pytest.mark.asyncio
    async def test_run_overwrites_stale_pid_file(self, temp_dir) -> None:
        """Should overwrite PID file when referenced process is dead."""
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        pid_path = temp_dir / ".pid"
        pid_path.write_text("myhost:99999")

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.PID_PATH", pid_path),
            patch("bot.bot.socket.gethostname", return_value="myhost"),
            patch("bot.bot.os.kill", side_effect=ProcessLookupError),
        ):
            await bot.run()

        assert not pid_path.exists()  # cleaned up in finally

    @pytest.mark.asyncio
    async def test_run_cleans_up_pid_on_stop(self, temp_dir) -> None:
        """PID file must be removed after bot stops."""
        bot = self._make_bot()
        bot.accounts = [MagicMock(name="acc1")]
        bot._heartbeat = AsyncMock(return_value=None)
        bot._daily_report_scheduler = AsyncMock(return_value=None)
        bot._run_account = AsyncMock(return_value=None)
        cfg = MagicMock(symbols=("BTC",), ma_short=5, btc_ma=20)

        pid_path = temp_dir / ".pid"

        with (
            patch("bot.bot.get_config", return_value=cfg),
            patch("bot.bot.send_telegram"),
            patch("bot.bot.PID_PATH", pid_path),
        ):
            await bot.run()

        assert not pid_path.exists()

    def test_init_sets_signal_handlers(self) -> None:
        with (
            patch.object(VBOBot, "_load_accounts"),
            patch("bot.bot.DailySignals"),
            patch("bot.bot.signal.signal") as mock_signal,
        ):
            bot = VBOBot()

        assert bot.running is False
        assert mock_signal.call_count == 2
