"""VBO trading bot."""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from pathlib import Path

from . import slippage
from .account import Account
from .config import get_config
from .market import DailySignals, Signal, get_price
from .performance.equity import append_snapshot
from .performance.flow_sync import FlowSyncError, UpbitFlowClient, sync_flows
from .utils import abatch_notifications, send_telegram, send_telegram_error

log = logging.getLogger("vbo")
DAILY_REPORT_HOUR = 9  # KST 09:00
SIGNAL_WAIT_SEC = 300.0  # how long the daily report waits for signals to appear
SELL_RETRY_SEC = 30.0  # pause between attempts at an opening sell that failed
STALL_SEC = 300.0  # an account loop silent for this long is considered hung
KST = timezone(timedelta(hours=9))
HEARTBEAT_PATH = Path("logs/.heartbeat")
PID_PATH = Path("logs/.pid")


def _session_start_kst() -> datetime:
    """Return the start of the current trading session (09:00 KST today or yesterday)."""
    now = datetime.now(KST)
    base = now.replace(hour=9, minute=0, second=0, microsecond=0)
    if now.time() < dt_time(9):
        base -= timedelta(days=1)
    return base


class VBOBot:
    """Multi-account VBO trading bot."""

    def __init__(self) -> None:
        self.accounts: list[Account] = []
        self.signals = DailySignals()
        self.running = False
        self._last_report_date: str | None = None
        self._last_tick: dict[str, float] = {}  # account -> monotonic time of last pass
        self._load_accounts()
        signal.signal(signal.SIGINT, lambda *_: setattr(self, "running", False))
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "running", False))

    def _load_accounts(self) -> None:
        """Load accounts from env (ACCOUNT_N_NAME/ACCESS_KEY/SECRET_KEY)."""
        consecutive_empty = 0
        for i in range(1, 100):
            name = os.getenv(f"ACCOUNT_{i}_NAME")
            key = os.getenv(f"ACCOUNT_{i}_ACCESS_KEY")
            secret = os.getenv(f"ACCOUNT_{i}_SECRET_KEY")

            if not any([name, key, secret]):
                consecutive_empty += 1
                if consecutive_empty >= 3:
                    break
                continue
            consecutive_empty = 0
            if not all([name, key, secret]):
                log.warning(f"Skipping ACCOUNT_{i}: incomplete credentials")
                continue

            self.accounts.append(Account(name, key, secret))  # type: ignore[arg-type]

        if not self.accounts:
            log.error("No accounts configured")
            sys.exit(1)
        log.info(f"Loaded {len(self.accounts)} account(s)")

    async def _run_account(self, account: Account) -> None:
        """Trading loop for single account."""
        cfg = get_config()
        last_trading_date: str | None = None
        sells_done: set[str] = set()  # symbols whose opening sell is settled today
        next_sell_at = 0.0

        while self.running:
            self._last_tick[account.name] = time.monotonic()
            try:
                # Detect trading-day rollover (09:00 KST)
                trading_date = DailySignals._trading_date()
                if trading_date != last_trading_date:
                    last_trading_date = trading_date
                    sells_done.clear()
                    next_sell_at = 0.0
                    # Let the new daily candle settle on Upbit's side before the
                    # first recalc. `await` — a bare sleep here froze the event
                    # loop (every account plus the report scheduler) for a second.
                    await asyncio.sleep(1)

                # One Telegram per pass: the opening sell and the buy loop can each
                # fill several symbols, and one message per order is a burst.
                async with abatch_notifications():
                    try:
                        await asyncio.to_thread(account.reconcile_pending_buys)
                    except Exception as e:
                        log.error(f"[{account.name}] Pending reconcile error: {e}")
                        send_telegram_error(
                            f"[{account.name}] Pending reconcile failed: {e}",
                            key=f"{account.name}:pending-reconcile",
                        )
                    sigs = await asyncio.to_thread(self.signals.all)
                    if not sigs:
                        await asyncio.sleep(10)
                        continue

                    # Opening sell: settled ONCE per symbol per trading day, when its
                    # signal first arrives. A sell that fails, or a signal that is
                    # missing, stays open and is retried — giving up here would hold
                    # the position for another full day. Positions entered during the
                    # current session are never sold intra-day.
                    if len(sells_done) < len(cfg.symbols) and time.monotonic() >= next_sell_at:
                        session_start = _session_start_kst()
                        for symbol in cfg.symbols:
                            if symbol in sells_done:
                                continue
                            sig = sigs.get(symbol)
                            if not sig or account.has_pending_buy(symbol):
                                continue
                            pos = account.positions.get(symbol)
                            if not pos or not sig.should_sell:
                                sells_done.add(symbol)
                                continue
                            # Skip if position was entered this session (e.g. after restart)
                            entry_dt = datetime.fromisoformat(pos.entry_time)
                            if entry_dt.tzinfo is None:
                                entry_dt = entry_dt.replace(tzinfo=KST)
                            if entry_dt >= session_start:
                                sells_done.add(symbol)
                                continue
                            sold = await asyncio.to_thread(account.sell, symbol, sig)
                            if sold or not account.positions.has(symbol):
                                sells_done.add(symbol)
                            else:
                                next_sell_at = time.monotonic() + SELL_RETRY_SEC

                    # Collect buy candidates
                    buys = []
                    for symbol in cfg.symbols:
                        sig = sigs.get(symbol)
                        can_attempt_buy = account.can_attempt_buy(symbol)
                        if (
                            not sig
                            or not sig.can_buy
                            or account.positions.has(symbol)
                            or not can_attempt_buy
                        ):
                            continue
                        price = await asyncio.to_thread(get_price, symbol)
                        if price and price >= sig.target_price:
                            buys.append((symbol, sig.target_price))

                    # Execute buys with portfolio allocation
                    if buys:
                        cash = await asyncio.to_thread(account.balance, "KRW")
                        equity = cash
                        for s in cfg.symbols:
                            pos = account.positions.get(s)
                            if not pos:
                                continue
                            qty = pos.quantity  # bot-tracked, not full wallet balance
                            price = await asyncio.to_thread(get_price, s)
                            if price is None:
                                log.warning(
                                    f"[{account.name}] Price unavailable for {s} during equity calc, skipping buys"
                                )
                                buys.clear()
                                break
                            equity += qty * price
                        alloc = equity / len(cfg.symbols) if buys else 0.0

                        for symbol, target in buys:
                            amount = min(alloc, cash * 0.99)
                            if amount <= 0:
                                continue
                            await asyncio.to_thread(
                                account.buy, symbol, target, amount, sigs.get(symbol)
                            )
                            cash = await asyncio.to_thread(account.balance, "KRW")
                            await asyncio.sleep(cfg.ORDER_DELAY_SEC)

                await asyncio.sleep(cfg.CHECK_INTERVAL_SEC)

            except Exception as e:
                log.error(f"[{account.name}] Error: {e}")
                send_telegram_error(f"[{account.name}] Loop error: {e}", key=f"{account.name}:loop")
                await asyncio.sleep(5)

    def _tracked_accounts(self) -> list[Account]:
        """Subset of accounts whose equity should be recorded for Twitter.

        Defaults to ALL accounts. Set `TWITTER_TRACK_ACCOUNTS=name1,name2` in
        .env to restrict the snapshot/flow-sync to specific accounts (e.g.
        publish only the sub-account that's used as a track record).
        """
        raw = os.getenv("TWITTER_TRACK_ACCOUNTS", "").strip()
        if not raw:
            return self.accounts
        names = {n.strip() for n in raw.split(",") if n.strip()}
        return [a for a in self.accounts if a.name in names]

    def _daily_report(self, sigs: dict[str, Signal]) -> None:
        """Send daily status report via Telegram (one message)."""
        cfg = get_config()

        # Quote each symbol once and reuse — the signal block and every account's
        # position valuation used to re-fetch the same prices.
        prices = {s: get_price(s) for s in cfg.symbols}

        lines = [
            f"📊 <b>Daily Report</b> · {datetime.now(KST):%Y-%m-%d}",
        ]

        # Entry gate is market-wide (BTC filter), so it belongs above the symbols
        any_sig = next((sigs[s] for s in cfg.symbols if s in sigs), None)
        if any_sig:
            gate = "✅ open" if any_sig.can_buy else "❌ closed"
            lines.append(f"<i>Entry gate (BTC MA{cfg.btc_ma}) {gate}</i>")
        lines.append("")

        # Per-symbol: exit state, current price, breakout target
        missing_signals = []
        for symbol in cfg.symbols:
            sig = sigs.get(symbol)
            if not sig:
                missing_signals.append(symbol)
                lines.append(f"<b>{symbol}</b> ⚠️ signal unavailable")
                continue
            state = "🔴 sell" if sig.should_sell else "🟢 hold"
            lines.append(f"<b>{symbol}</b> {state}")
            price = prices.get(symbol)
            if price and sig.target_price:
                gap = (price / sig.target_price - 1) * 100
                lines.append(f"  now {price:,.0f} · tgt {sig.target_price:,.0f} ({gap:+.2f}%)")
            else:
                lines.append(f"  tgt {sig.target_price:,.0f} · price unavailable")
        if missing_signals:
            lines.append("  ↳ Upbit OHLCV fetch failed; bot retries every 30s")
            log.error(f"Daily report sent without signals for: {missing_signals}")
        lines.append("")

        # Accounts
        totals: dict[str, float] = {}
        account_blocks: list[str] = []
        # Accounts whose equity could not be fully valued — their totals are
        # understated, so they must not reach the track-record snapshot.
        unvalued: set[str] = set()
        for account in self.accounts:
            krw = account.try_balance("KRW")
            if krw is None:
                unvalued.add(account.name)
                krw = 0.0
            total = krw

            position_lines = []
            # Tracked positions in symbols dropped from SYMBOLS still hold value;
            # iterating cfg.symbols alone would silently omit them from equity.
            for symbol in dict.fromkeys([*cfg.symbols, *account.positions.symbols]):
                pos = account.positions.get(symbol)
                if not pos:
                    continue
                qty = account.try_balance(symbol)
                price = prices.get(symbol) if symbol in prices else get_price(symbol)
                if qty is None or not price:
                    # Valuing an open position at 0 would understate equity; the
                    # snapshot below is skipped rather than recording a fiction.
                    unvalued.add(account.name)
                    position_lines.append(f"  {symbol} ⚠️ value unavailable")
                    continue
                value = qty * price
                total += value
                pnl = (price / pos.entry_price - 1) * 100 if pos.entry_price else 0
                position_lines.append(f"  {symbol} {qty:.4f} · {value:,.0f} KRW ({pnl:+.2f}%)")

            block = [f"<b>{account.name}</b> · {total:,.0f} KRW"]
            if position_lines:
                block.extend(position_lines)
                block.append(f"  cash {krw:,.0f} KRW")
            else:
                block.append("  (all cash)")
            account_blocks.extend(block)
            totals[account.name] = total

        lines.extend(account_blocks)
        if len(self.accounts) > 1:
            lines.append(f"<b>Total</b> · {sum(totals.values()):,.0f} KRW")
        lines.append("")

        # Realized execution cost across all accounts' logged fills
        try:
            stats = slippage.recent_stats(
                [a.name for a in self.accounts], days=cfg.SLIPPAGE_WINDOW_DAYS
            )
            lines.extend(slippage.report_lines(stats, cfg.SLIPPAGE_WINDOW_DAYS))
        except Exception as e:
            log.warning(f"Slippage stats failed: {e}")

        send_telegram("\n".join(lines).strip())
        log.info("Daily report sent")

        # Track-record automation: only the subset configured via
        # TWITTER_TRACK_ACCOUNTS (defaults to all accounts).
        tracked = self._tracked_accounts()
        if not tracked:
            log.warning("TWITTER_TRACK_ACCOUNTS matched no accounts; skipping snapshot + flow sync")
            return

        # Pull KRW deposits/withdraws and append any new ones to flows.csv.
        # Must run BEFORE the snapshot so today's flow is on file when the
        # tweet script later subtracts it from the equity change.
        try:
            added = sync_flows([(a.name, UpbitFlowClient(a._api)) for a in tracked])
            if added:
                log.info(f"Flow sync: {added} new flow(s) recorded")
        except FlowSyncError as e:
            # An unrecorded deposit/withdrawal is booked as trading P&L by the
            # track record, so a failed fetch must be seen, not just logged.
            if e.added:
                log.info(f"Flow sync: {e.added} new flow(s) recorded")
            log.error(f"Flow sync incomplete: {e}")
            send_telegram_error(f"Flow sync incomplete — {e}", key="flow_sync")
        except Exception as e:
            log.error(f"Flow sync failed: {e}")
            send_telegram_error(f"Flow sync failed — {e}", key="flow_sync")

        # Record tracked-equity for the Twitter track-record automation.
        # Idempotent on same-day re-runs; bot restarts intra-day just overwrite.
        # Skipped when a *tracked* account couldn't be fully valued: the row
        # would understate equity, and it overwrites today's good one. An
        # untracked account's gap is irrelevant — it isn't in the sum.
        blocked = sorted(unvalued.intersection(a.name for a in tracked))
        if blocked:
            log.error(f"Equity snapshot skipped: incomplete valuation for {blocked}")
            send_telegram_error(
                f"Equity snapshot skipped — incomplete valuation for {', '.join(blocked)}",
                key="snapshot:unvalued",
            )
            return

        try:
            tracked_total = sum(totals[a.name] for a in tracked)
            append_snapshot(tracked_total)
            names = ", ".join(a.name for a in tracked)
            log.info(f"Equity snapshot recorded: {tracked_total:,.0f} KRW ({names})")
        except Exception as e:
            log.warning(f"Equity snapshot failed: {e}")

    async def _heartbeat(self) -> None:
        """Write heartbeat timestamp for Docker healthcheck.

        Withheld while an account loop is stuck: pyupbit sends its requests
        without a timeout, so one hung call freezes that account for good while
        this task, on its own, would keep reporting a healthy bot.
        """
        HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        while self.running:
            now = time.monotonic()
            hung = [name for name, t in self._last_tick.items() if now - t > STALL_SEC]
            if hung:
                log.error(f"Trading loop hung for: {hung}")
                await asyncio.to_thread(
                    send_telegram_error,
                    f"Trading loop hung for {', '.join(hung)} — restart the bot",
                    key="loop:hung",
                )
            else:
                with contextlib.suppress(Exception):
                    HEARTBEAT_PATH.write_text(str(time.time()))
            await asyncio.sleep(30)

    async def _daily_report_scheduler(self) -> None:
        """Send one report per trading day, at/after 09:00 KST.

        Keyed on the trading date rather than a "reported today" flag plus a
        one-minute window: the window could be missed entirely (30s poll, blocking
        report work), and a missed window meant no report at all that day.
        """
        while self.running:
            trading_date = DailySignals._trading_date()
            now = datetime.now(KST)

            if now.time() >= dt_time(DAILY_REPORT_HOUR) and trading_date != self._last_report_date:
                # Wait out a transient signal-fetch failure at the candle rollover
                # rather than reporting "(no signal)" and giving up until tomorrow.
                sigs = await asyncio.to_thread(
                    self.signals.wait_for_all,
                    SIGNAL_WAIT_SEC,
                    should_continue=lambda: self.running,
                )
                if not self.running:
                    break  # stopped mid-wait; don't start report I/O during shutdown
                await asyncio.to_thread(self._daily_report, sigs)
                self._last_report_date = trading_date

            await asyncio.sleep(30)

    async def run(self) -> None:
        """Run bot."""
        # Single-instance guard.
        # PID file format: "hostname:pid" — hostname distinguishes containers/hosts
        # so that a stale file from a previous container (different hostname) is ignored.
        my_hostname = socket.gethostname()
        if PID_PATH.exists():
            try:
                stored = PID_PATH.read_text().strip()
                stored_host, pid_str = stored.split(":", 1)
                if stored_host == my_hostname:
                    pid = int(pid_str)
                    # Our own PID is a leftover: in Docker the bot is always PID 1
                    # and a restarted container keeps its hostname, so after a hard
                    # kill the file would otherwise block every restart.
                    alive = pid != os.getpid()
                    if alive:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            alive = False
                        except PermissionError:
                            pass  # process exists but owned by another user
                    if alive:
                        log.error(f"Another instance is already running (PID {pid}). Exiting.")
                        send_telegram_error(
                            f"Bot startup blocked: another instance already running (PID {pid})",
                            key="startup:duplicate",
                        )
                        sys.exit(1)
                    log.warning("Stale PID file found, overwriting")
                else:
                    log.warning(f"PID file from different host ({stored_host}), overwriting")
            except ValueError:
                log.warning("Stale PID file found, overwriting")

        PID_PATH.parent.mkdir(parents=True, exist_ok=True)
        PID_PATH.write_text(f"{my_hostname}:{os.getpid()}")

        self.running = True
        cfg = get_config()

        log.info("=" * 50)
        log.info(
            f"VBO Bot V1.1 | {', '.join(cfg.symbols)} | Exit EMA{cfg.ma_short} / Entry BTC{cfg.btc_ma}"
        )
        log.info("=" * 50)

        # Banner + opening report go out as a single Telegram
        async with abatch_notifications():
            send_telegram(
                f"🤖 <b>VBO Bot Started</b>\n"
                f"<i>{', '.join(cfg.symbols)} · {len(self.accounts)} account(s) · "
                f"entry BTC MA{cfg.btc_ma} / exit EMA{cfg.ma_short}</i>"
            )

            # Report on startup so operators see current state immediately
            try:
                # Claimed from before the report runs: a start just under 09:00
                # would otherwise finish after the rollover and mark TODAY as
                # reported, suppressing the real 09:00 report for the whole day.
                reported_for = DailySignals._trading_date()
                sigs = await asyncio.to_thread(self.signals.all)
                if sigs:
                    await asyncio.to_thread(self._daily_report, sigs)
                    self._last_report_date = reported_for
            except Exception as e:
                log.warning(f"Startup report failed: {e}")

        try:
            await asyncio.gather(
                self._heartbeat(),
                self._daily_report_scheduler(),
                *[self._run_account(a) for a in self.accounts],
            )
        finally:
            PID_PATH.unlink(missing_ok=True)
            log.info("Bot stopped")
            send_telegram("🛑 <b>VBO Bot Stopped</b>")
