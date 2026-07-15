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

from .account import Account
from .config import get_config
from .market import DailySignals, Signal, get_price
from .performance.equity import append_snapshot
from .performance.flow_sync import sync_flows
from .utils import send_telegram, send_telegram_error

log = logging.getLogger("vbo")
DAILY_REPORT_HOUR = 9  # KST 09:00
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
        sell_checked_for_date: bool = False  # opening sell runs exactly once per day

        while self.running:
            try:
                # Detect trading-day rollover (09:00 KST)
                trading_date = DailySignals._trading_date()
                if trading_date != last_trading_date:
                    last_trading_date = trading_date
                    sell_checked_for_date = False
                    time.sleep(1)  # wait for signals to recalc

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

                # Opening sell: runs ONCE per trading day (at 09:00 KST) when signals first arrive.
                # Positions entered during the current session are never sold intra-day.
                if not sell_checked_for_date:
                    session_start = _session_start_kst()
                    for symbol in cfg.symbols:
                        sig = sigs.get(symbol)
                        pos = account.positions.get(symbol)
                        if not (
                            sig and pos and sig.should_sell and not account.has_pending_buy(symbol)
                        ):
                            continue
                        # Skip if position was entered this session (e.g. after restart)
                        entry_dt = datetime.fromisoformat(pos.entry_time)
                        if entry_dt.tzinfo is None:
                            entry_dt = entry_dt.replace(tzinfo=KST)
                        if entry_dt >= session_start:
                            continue
                        await asyncio.to_thread(account.sell, symbol, sig)
                    sell_checked_for_date = True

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
        """Send daily status report via Telegram."""
        cfg = get_config()

        lines = ["📊 <b>Daily Report</b>", ""]

        # Signals
        lines.append("<b>Signals:</b>")
        for symbol in cfg.symbols:
            sig = sigs.get(symbol)
            if sig:
                price = get_price(symbol) or 0
                lines.append(f"  {symbol}: target {sig.target_price:,.0f} / now {price:,.0f}")
            else:
                lines.append(f"  {symbol}: (no signal)")

        # Entry/exit conditions (derived from first symbol's signal for BTC filter)
        any_sig = next((sigs[s] for s in cfg.symbols if s in sigs), None)
        if any_sig:
            entry_flag = "✅" if any_sig.can_buy else "❌"
            lines.append("")
            lines.append("<b>Conditions:</b>")
            lines.append(f"  Entry (BTC MA{cfg.btc_ma}): {entry_flag}")
            for symbol in cfg.symbols:
                sig = sigs.get(symbol)
                if sig:
                    exit_flag = "🔴 sell" if sig.should_sell else "🟢 hold"
                    lines.append(f"  Exit {symbol} (EMA{cfg.ma_short}): {exit_flag}")
        lines.append("")

        # Accounts
        totals: dict[str, float] = {}
        for account in self.accounts:
            krw = account.balance("KRW")
            total = krw

            lines.append(f"<b>[{account.name}]</b>")

            positions = []
            for symbol in cfg.symbols:
                pos = account.positions.get(symbol)
                if pos:
                    price = get_price(symbol) or 0
                    qty = account.balance(symbol)
                    value = qty * price
                    total += value
                    pnl = (price / pos.entry_price - 1) * 100 if pos.entry_price else 0
                    positions.append(f"  {symbol}: {qty:.4f} ({pnl:+.2f}%)")

            if positions:
                lines.append("  Positions:")
                lines.extend(positions)
            else:
                lines.append("  Positions: None")

            lines.append(f"  KRW: {krw:,.0f}")
            lines.append(f"  Total: {total:,.0f}")
            lines.append("")
            totals[account.name] = total

        send_telegram("\n".join(lines))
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
            added = sync_flows([(a.name, a._api) for a in tracked])
            if added:
                log.info(f"Flow sync: {added} new flow(s) recorded")
        except Exception as e:
            log.warning(f"Flow sync failed: {e}")

        # Record tracked-equity for the Twitter track-record automation.
        # Idempotent on same-day re-runs; bot restarts intra-day just overwrite.
        try:
            tracked_total = sum(totals[a.name] for a in tracked)
            append_snapshot(tracked_total)
            names = ", ".join(a.name for a in tracked)
            log.info(f"Equity snapshot recorded: {tracked_total:,.0f} KRW ({names})")
        except Exception as e:
            log.warning(f"Equity snapshot failed: {e}")

    async def _heartbeat(self) -> None:
        """Write heartbeat timestamp for Docker healthcheck."""
        HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
        while self.running:
            with contextlib.suppress(Exception):
                HEARTBEAT_PATH.write_text(str(time.time()))
            await asyncio.sleep(30)

    async def _daily_report_scheduler(self) -> None:
        """Schedule daily report at 9AM KST."""
        reported_today = False

        while self.running:
            now = datetime.now(KST)
            is_report_time = now.time() > dt_time(DAILY_REPORT_HOUR) and now.time() < dt_time(
                DAILY_REPORT_HOUR, 1
            )

            if is_report_time and not reported_today:
                sigs = await asyncio.to_thread(self.signals.all)
                await asyncio.to_thread(self._daily_report, sigs)
                reported_today = True
            elif now.time() <= dt_time(DAILY_REPORT_HOUR):
                # Reset before the report window each day
                reported_today = False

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
                    alive = True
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

        send_telegram(
            f"🤖 <b>VBO Bot Started</b>\n"
            f"Symbols: {', '.join(cfg.symbols)}\n"
            f"Accounts: {len(self.accounts)}"
        )

        # Send daily report on startup so operators see current state immediately
        try:
            sigs = await asyncio.to_thread(self.signals.all)
            if sigs:
                await asyncio.to_thread(self._daily_report, sigs)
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
