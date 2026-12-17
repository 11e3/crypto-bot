"""Trading account management."""

import json
import logging
import time
from pathlib import Path
from typing import Any, NamedTuple

import pyupbit

from . import slippage
from .config import get_config, order_limiter
from .logger import Trade, TradeLogger
from .market import Signal, get_price
from .tracker import PositionTracker
from .upbit_http import signed_get
from .utils import send_telegram, send_telegram_error

log = logging.getLogger("vbo")


class Fill(NamedTuple):
    """Outcome of an order lookup.

    `measured` separates a real execution price from a stand-in quote — only the
    former may be used to compute slippage. See `Account._get_fill`.
    """

    price: float
    qty: float
    fee: float
    measured: bool = False


class Account:
    """Upbit trading account."""

    ZERO_BALANCE_RETRY_LIMIT = 3
    BUY_RETRY_COOLDOWN_SEC = 300.0
    PENDING_BUY_TIMEOUT_SEC = 1800.0
    DUST_THRESHOLD_KRW = 1000.0  # residual below this is treated as dust after sell
    SLIPPAGE_ALERT_PCT = 0.5  # adverse fill beyond this gets a Telegram warning

    def __init__(self, name: str, access_key: str, secret_key: str):
        self.name = name
        self._api = pyupbit.Upbit(access_key, secret_key)
        self.positions = PositionTracker(name)
        self._logger = TradeLogger(name)
        self._zero_balance_counts: dict[str, int] = {}
        self._buy_block_until: dict[str, float] = {}
        self._pending_buys: dict[str, dict[str, float | str | None]] = {}
        self._state_path = Path(f"logs/{name}/runtime_state.json")
        self._load_runtime_state()
        log.info(f"[{name}] Initialized")

    def can_attempt_buy(self, symbol: str) -> bool:
        """Check whether symbol buy attempts are temporarily blocked."""
        if symbol in self._pending_buys:
            return False
        return time.time() >= self._buy_block_until.get(symbol, 0.0)

    def has_pending_buy(self, symbol: str) -> bool:
        """Return True if there is an unresolved pending buy for this symbol."""
        return symbol in self._pending_buys

    def _load_runtime_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            data = json.loads(self._state_path.read_text())
            block = data.get("buy_block_until", {})
            pending = data.get("pending_buys", {})
            zero_counts = data.get("zero_balance_counts", {})
            if isinstance(block, dict):
                self._buy_block_until = {
                    str(k): float(v) for k, v in block.items() if isinstance(v, (int, float))
                }
            if isinstance(pending, dict):
                clean: dict[str, dict[str, float | str | None]] = {}
                for symbol, payload in pending.items():
                    if not isinstance(payload, dict):
                        continue
                    uuid = payload.get("uuid")
                    amount = payload.get("amount")
                    fallback_price = payload.get("fallback_price")
                    pre_qty = payload.get("pre_qty")
                    created_at = payload.get("created_at")
                    if not isinstance(uuid, str) or not isinstance(amount, (int, float)):
                        continue
                    if not isinstance(fallback_price, (int, float)) or not isinstance(
                        created_at, (int, float)
                    ):
                        continue
                    clean[str(symbol)] = {
                        "uuid": uuid,
                        "amount": float(amount),
                        "fallback_price": float(fallback_price),
                        "pre_qty": float(pre_qty) if isinstance(pre_qty, (int, float)) else None,
                        "created_at": float(created_at),
                    }
                self._pending_buys = clean
            if isinstance(zero_counts, dict):
                self._zero_balance_counts = {
                    str(k): int(v) for k, v in zero_counts.items() if isinstance(v, (int, float))
                }
        except Exception as e:
            log.warning(f"[{self.name}] Runtime state load failed: {e}")

    def _save_runtime_state(self) -> None:
        try:
            payload = {
                "buy_block_until": self._buy_block_until,
                "pending_buys": self._pending_buys,
                "zero_balance_counts": self._zero_balance_counts,
            }
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, indent=2))
            tmp.replace(self._state_path)
        except Exception as e:
            log.warning(f"[{self.name}] Runtime state save failed: {e}")

    def _set_buy_block(self, symbol: str, cooldown: float | None = None) -> None:
        until = time.time() + (cooldown if cooldown is not None else self.BUY_RETRY_COOLDOWN_SEC)
        self._buy_block_until[symbol] = until
        self._save_runtime_state()

    def _clear_buy_block(self, symbol: str) -> None:
        self._buy_block_until.pop(symbol, None)
        self._save_runtime_state()

    def reconcile_pending_buys(self) -> None:
        """Try to resolve pending buys and materialize positions safely."""
        if not self._pending_buys:
            return
        now = time.time()
        for symbol, pending in list(self._pending_buys.items()):
            uuid = pending.get("uuid")
            amount = pending.get("amount")
            fallback_price = pending.get("fallback_price")
            pre_qty = pending.get("pre_qty")
            created_at = pending.get("created_at")
            if not isinstance(uuid, str) or not isinstance(amount, (int, float)):
                continue
            if not isinstance(fallback_price, (int, float)):
                continue
            # An empty uuid marks an order whose reply was lost: only the balance
            # can tell whether it filled.
            fallback = float(fallback_price)
            fill = self._get_fill(uuid, fallback) if uuid else Fill(fallback, 0.0, 0.0)
            fill_price, fill_qty, fill_fee = fill.price, fill.qty, fill.fee
            measured = fill.measured
            if fill_qty <= 0:
                post_qty = self._get_balance_value(symbol, log_error=False)
                if isinstance(pre_qty, (int, float)) and post_qty is not None:
                    fill_qty = max(0.0, post_qty - float(pre_qty))
                    fill_price = float(amount) / fill_qty if fill_qty else float(fallback_price)
                    measured = False
            if fill_qty <= 0:
                pending_age = (
                    now - float(created_at) if isinstance(created_at, (int, float)) else 0.0
                )
                if pending_age >= self.PENDING_BUY_TIMEOUT_SEC or (
                    uuid and self._is_order_closed_without_fill(uuid)
                ):
                    self._pending_buys.pop(symbol, None)
                    self._clear_buy_block(symbol)
                    self._save_runtime_state()
                    send_telegram_error(
                        f"[{self.name}] Pending buy expired/closed without fill {symbol}",
                        key=f"{self.name}:pending-expire:{symbol}",
                    )
                continue
            self.positions.add(symbol, fill_qty, fill_price)
            self._zero_balance_counts.pop(symbol, None)
            self._pending_buys.pop(symbol, None)
            self._clear_buy_block(symbol)
            post_balance = self._get_balance_value("KRW", log_error=False) or 0.0
            pos_after = self.positions.get(symbol)
            # The stored fallback_price is the quote taken when the order went
            # out, so it is still the right slippage reference on recovery.
            slip = (
                self._measure_slippage("BUY", symbol, float(fallback_price), fill_price, fill_qty)
                if measured
                else None
            )
            self._logger.log(
                Trade.buy(
                    order_id=uuid,
                    symbol=f"KRW-{symbol}",
                    price=fill_price,
                    qty=fill_qty,
                    amount=fill_price * fill_qty,
                    fee=fill_fee,
                    fee_currency="KRW",
                    signal_data={
                        "recovery": True,
                        "pending_amount": float(amount),
                        "fallback_price": float(fallback_price),
                    },
                    account_balance_krw=post_balance,
                    position_after=(
                        {"qty": pos_after.quantity, "avg_price": pos_after.entry_price}
                        if pos_after
                        else {}
                    ),
                    slippage=slip,
                    notes="pending-buy recovered",
                )
            )
            send_telegram(
                f"🟢 <b>BUY RECOVERED</b> · {self.name} · {symbol}\n"
                f"{fill_qty:.8f} @ {fill_price:,.0f} → {fill_price * fill_qty:,.0f} KRW"
                f"{slippage.format_telegram(slip)}"
            )
            log.info(f"[{self.name}] BUY recovered {symbol}: {fill_qty:.8f} @ {fill_price:,.0f}")
            self._save_runtime_state()

    def _is_order_closed_without_fill(self, uuid: str) -> bool:
        """Return True when order is terminal and has no executed quantity."""
        try:
            order_limiter.wait()
            info = self._fetch_order(uuid)
        except Exception as e:
            log.warning(f"[{self.name}] Order status check failed for {uuid}: {e}")
            return False
        if not isinstance(info, dict):
            return False

        state = info.get("state")
        if state not in ("done", "cancel"):
            return False

        try:
            trades = info.get("trades", [])
            if isinstance(trades, list) and trades:
                qty = sum(float(t.get("volume", 0) or 0) for t in trades if isinstance(t, dict))
                return qty <= 0
            executed = float(info.get("executed_volume", 0) or 0)
            return executed <= 0
        except Exception as e:
            log.warning(f"[{self.name}] Order fill check failed for {uuid}: {e}")
            return False

    def balance(self, currency: str = "KRW") -> float:
        """Get balance, treating an API failure as zero."""
        bal = self.try_balance(currency)
        return bal if bal is not None else 0.0

    def try_balance(self, currency: str = "KRW") -> float | None:
        """Balance, or None when the API call failed — as opposed to a real zero.

        Equity math needs the distinction: a swallowed failure reads as an empty
        account and would be recorded as a near-zero net worth.
        """
        return self._get_balance_value(currency)

    def _get_balance_value(self, currency: str, *, log_error: bool = True) -> float | None:
        """Get balance value. Returns None on API failure."""
        try:
            order_limiter.wait()
            bal = self._api.get_balance(currency)
            if bal is None:
                # pyupbit swallows every API error and returns None; a currency
                # that is simply not held comes back as 0.
                raise RuntimeError("no answer from Upbit")
            return float(bal)
        except Exception as e:
            if log_error:
                log.error(f"[{self.name}] Balance error ({currency}): {e}")
            return None

    def _fetch_order(self, uuid: str) -> Any:
        """Read one order. Not `pyupbit.get_order`: Upbit rejects how it sends the query."""
        return signed_get(self._api, "order", {"uuid": uuid})

    def _get_fill(self, uuid: str, fallback: float) -> Fill:
        """Get fill price, quantity, and paid fee from a terminal order.

        Returns a fill with `qty=0` for non-terminal orders or on error.
        Fee is in KRW for KRW-market orders (Upbit's `paid_fee` field).

        `measured` is True only when the price is the exchange's own execution
        average (`trades[].funds / trades[].volume`). Everywhere else `price` is
        the caller's pre-order quote standing in for an unknown fill price —
        good enough to book a position, but not a real measurement, so slippage
        must not be computed from it.
        """
        try:
            order_limiter.wait()
            info = self._fetch_order(uuid)
            if info and info.get("state") in ("done", "cancel"):
                paid_fee = float(info.get("paid_fee", 0) or 0)
                trades = info.get("trades", [])
                if trades:
                    krw = sum(float(t.get("funds", 0) or 0) for t in trades if isinstance(t, dict))
                    qty = sum(float(t.get("volume", 0) or 0) for t in trades if isinstance(t, dict))
                    if qty:
                        return Fill(krw / qty, qty, paid_fee, measured=True)
                    return Fill(fallback, qty, paid_fee)
                # No trade list. Upbit's `price` is NOT a unit price here — on a
                # market buy (ord_type="price") it is the KRW amount ordered, and
                # on a market sell it is null. Take the quantity, keep the quote.
                executed = float(info.get("executed_volume", 0) or 0)
                return Fill(fallback, executed, paid_fee)
            # Order not yet terminal — do not trust partial executed_volume
            return Fill(fallback, 0.0, 0.0)
        except Exception as e:
            log.warning(f"[{self.name}] _get_fill failed for {uuid}: {e}")
            return Fill(fallback, 0.0, 0.0)

    def _measure_slippage(
        self, side: str, symbol: str, reference: float, fill_price: float, qty: float
    ) -> slippage.Slippage | None:
        """Measure a fill against the price it was ordered on, alerting on bad ones.

        Callers must only reach here with a real execution price (`Fill.measured`)
        and a real quote as `reference`. Anything else would book a fabricated
        number into the CSV and skew the 30-day stats.
        """
        slip = slippage.measure(side, reference, fill_price, qty)
        if slip is None:
            return None

        log.info(
            f"[{self.name}] {side} {symbol} slippage {slip.pct:+.3f}% "
            f"(ref {reference:,.0f} → fill {fill_price:,.0f}, {slip.krw:+,.0f} KRW)"
        )
        if slip.pct > self.SLIPPAGE_ALERT_PCT:
            send_telegram_error(
                f"[{self.name}] High slippage on {side} {symbol}: {slip.pct:+.3f}% "
                f"(ref {reference:,.0f} → fill {fill_price:,.0f})",
                key=f"{self.name}:slippage:{side}:{symbol}",
            )
        return slip

    def buy(
        self,
        symbol: str,
        target: float,
        amount: float,
        signal: Signal | None = None,
    ) -> bool:
        """Market buy with late entry protection."""
        cfg = get_config()
        if amount < cfg.MIN_ORDER_KRW:
            return False
        if not self.can_attempt_buy(symbol):
            return False

        try:
            ticker = f"KRW-{symbol}"
            price = get_price(symbol)
            if not price:
                return False
            pre_qty = self._get_balance_value(symbol, log_error=False)
            if pre_qty is None:
                # Without a baseline a lost order reply could not be told from a
                # rejection, so do not order while the account is unreadable.
                return False

            # Late entry check: only reject if price is too far ABOVE target
            diff = (price / target - 1) * 100
            if diff > cfg.LATE_ENTRY_PCT:
                log.info(
                    f"[{self.name}] {symbol}: price {price:,.0f} too far above target {target:,.0f} ({diff:+.1f}%)"
                )
                return False

            order_limiter.wait()
            try:
                result = self._api.buy_market_order(ticker, amount)
            except Exception as e:
                log.error(f"[{self.name}] Buy order for {symbol} raised: {e}")
                result = None

            # No uuid means rejected, or accepted with the reply lost — pyupbit
            # returns None for both. The balance below decides; ordering again on
            # the next tick could buy twice.
            raw_uuid = result.get("uuid") if isinstance(result, dict) else None
            order_uuid = raw_uuid if isinstance(raw_uuid, str) else ""

            fill = Fill(price, 0.0, 0.0)
            for _ in range(3):
                time.sleep(0.5)
                if order_uuid:
                    fill = self._get_fill(order_uuid, price)
                if fill.qty > 0:
                    break
            fill_price, fill_qty, fill_fee = fill.price, fill.qty, fill.fee
            measured = fill.measured
            if fill_qty <= 0:
                post_qty = self._get_balance_value(symbol, log_error=False)
                if post_qty is not None:
                    delta_qty = max(0.0, post_qty - pre_qty)
                    fill_qty = delta_qty
                    # Derived from the KRW spent, so fee-inclusive — fine for the
                    # position's cost basis, too coarse to call it a measurement.
                    fill_price = amount / fill_qty if fill_qty else price
                    measured = False
                    if fill_qty <= 0 and not order_uuid:
                        log.error(f"[{self.name}] Buy order for {symbol} was not accepted")
                        send_telegram_error(
                            f"[{self.name}] Buy order not accepted {symbol}; "
                            f"pausing {self.BUY_RETRY_COOLDOWN_SEC / 60:.0f} min",
                            key=f"{self.name}:buy-rejected:{symbol}",
                        )
                        self._set_buy_block(symbol)
                        return False

            if fill_qty <= 0:
                self._pending_buys[symbol] = {
                    "uuid": order_uuid,
                    "amount": amount,
                    "fallback_price": price,
                    "pre_qty": pre_qty,
                    "created_at": time.time(),
                }
                self._save_runtime_state()
                send_telegram_error(
                    f"[{self.name}] Buy filled but quantity unresolved {symbol}",
                    key=f"{self.name}:buy-fill:{symbol}",
                )
                self._set_buy_block(symbol)
                return False

            self.positions.add(symbol, fill_qty, fill_price)
            self._zero_balance_counts.pop(symbol, None)
            self._pending_buys.pop(symbol, None)
            self._clear_buy_block(symbol)
            post_balance = self._get_balance_value("KRW", log_error=False) or 0.0
            pos_after = self.positions.get(symbol)
            slip = (
                self._measure_slippage("BUY", symbol, price, fill_price, fill_qty)
                if measured
                else None
            )
            signal_data: dict[str, object] = {
                "target_price": target,
                "current_price": price,
                "late_entry_pct": diff,
                "order_amount_krw": amount,
            }
            if signal is not None:
                signal_data.update(
                    {
                        "can_buy": signal.can_buy,
                        "signal_target_price": signal.target_price,
                    }
                )
            self._logger.log(
                Trade.buy(
                    order_id=order_uuid,
                    symbol=ticker,
                    price=fill_price,
                    qty=fill_qty,
                    amount=fill_price * fill_qty,
                    fee=fill_fee,
                    fee_currency="KRW",
                    signal_data=signal_data,
                    account_balance_krw=post_balance,
                    position_after=(
                        {"qty": pos_after.quantity, "avg_price": pos_after.entry_price}
                        if pos_after
                        else {}
                    ),
                    slippage=slip,
                )
            )

            log.info(f"[{self.name}] BUY {symbol}: {fill_qty:.8f} @ {fill_price:,.0f}")
            send_telegram(
                f"🟢 <b>BUY</b> · {self.name} · {symbol}\n"
                f"{fill_qty:.8f} @ {fill_price:,.0f} → {fill_price * fill_qty:,.0f} KRW"
                f"{slippage.format_telegram(slip)}"
            )
            return True

        except Exception as e:
            log.error(f"[{self.name}] Buy error {symbol}: {e}")
            send_telegram_error(
                f"[{self.name}] Buy failed {symbol}: {e}",
                key=f"{self.name}:buy:{symbol}",
            )
            return False

    def sell(self, symbol: str, signal: Signal | None = None) -> bool:
        """Market sell bot's position."""
        pos = self.positions.get(symbol)
        if not pos:
            return False

        try:
            balance_qty = self._get_balance_value(symbol)
            if balance_qty is None:
                raise RuntimeError("balance unavailable")
        except Exception as e:
            send_telegram_error(
                f"[{self.name}] Balance failed {symbol}: {e}",
                key=f"{self.name}:balance:{symbol}",
            )
            return False

        if balance_qty <= 0:
            zero_count = self._zero_balance_counts.get(symbol, 0) + 1
            self._zero_balance_counts[symbol] = zero_count
            self._save_runtime_state()
            if zero_count >= self.ZERO_BALANCE_RETRY_LIMIT:
                log.warning(
                    f"[{self.name}] {symbol} balance stayed zero ({zero_count}x), removing tracked position"
                )
                self.positions.remove(symbol)
                self._zero_balance_counts.pop(symbol, None)
                self._save_runtime_state()
                return False

            log.warning(
                f"[{self.name}] {symbol} balance is zero ({zero_count}/{self.ZERO_BALANCE_RETRY_LIMIT}), keeping tracked position"
            )
            send_telegram_error(
                f"[{self.name}] {symbol} balance is zero while position exists",
                key=f"{self.name}:balance-zero:{symbol}",
            )
            return False
        self._zero_balance_counts.pop(symbol, None)

        # Dust guard: balance too small to sell (exchange rounding residual)
        # `quote` is None when the price fetch failed; entry_price then stands in
        # for valuation only — it is not a quote, so it cannot anchor slippage.
        quote = get_price(symbol)
        price_now = quote or pos.entry_price
        if balance_qty * price_now < self.DUST_THRESHOLD_KRW:
            log.warning(
                f"[{self.name}] {symbol} balance is dust ({balance_qty:.8f} ≈ {balance_qty * price_now:.0f} KRW), removing position"
            )
            self.positions.remove(symbol)
            self._zero_balance_counts.pop(symbol, None)
            return False

        try:
            ticker = f"KRW-{symbol}"
            price = price_now  # already fetched above for dust guard

            # Liquidate the full wallet balance, including any manually purchased amount.
            qty = balance_qty
            if qty <= 0:
                return False

            order_limiter.wait()
            result = self._api.sell_market_order(ticker, qty)
            if not result:
                # Rejected, or the reply was lost. The caller retries, and the
                # retry sells whatever balance is then left, so it cannot double.
                send_telegram_error(
                    f"[{self.name}] Sell order not accepted {symbol}; will retry",
                    key=f"{self.name}:sell-rejected:{symbol}",
                )
                return False

            order_uuid = result.get("uuid") if isinstance(result, dict) else None
            if not isinstance(order_uuid, str) or not order_uuid:
                log.error(f"[{self.name}] Sell order for {symbol} returned no uuid")
                send_telegram_error(
                    f"[{self.name}] Sell order missing uuid {symbol}",
                    key=f"{self.name}:sell-uuid:{symbol}",
                )
                return False

            time.sleep(0.5)
            fill = self._get_fill(order_uuid, price)
            filled_qty = min(qty, fill.qty) if fill.qty > 0 else 0.0
            # Retry loop (matching buy path) — exchange may need time to settle
            for _ in range(2):
                if filled_qty > 0:
                    break
                time.sleep(0.5)
                fill = self._get_fill(order_uuid, price)
                filled_qty = min(qty, fill.qty) if fill.qty > 0 else 0.0
            fill_price, fill_fee = fill.price, fill.fee
            measured = fill.measured
            if filled_qty <= 0:
                post_qty = self._get_balance_value(symbol, log_error=False)
                if post_qty is not None:
                    # Quantity from the balance delta; the price stays the quote,
                    # so this fill carries no execution price to measure.
                    filled_qty = max(0.0, balance_qty - post_qty)
                    measured = False

            if filled_qty <= 0:
                # Order was submitted and accepted (we have a uuid).
                # Remove position to prevent double-sell on next loop tick.
                # If the sell truly didn't execute, the balance will remain
                # and the position is already gone — safer than retrying.
                log.warning(
                    f"[{self.name}] Sell fill unresolved for {symbol}, removing position to prevent double-sell"
                )
                self.positions.remove(symbol)
                self._zero_balance_counts.pop(symbol, None)
                send_telegram_error(
                    f"[{self.name}] Sell filled qty unresolved {symbol} — position removed",
                    key=f"{self.name}:sell-fill:{symbol}",
                )
                return False

            pnl_pct = (fill_price / pos.entry_price - 1) * 100 if pos.entry_price else 0
            pnl_krw = (fill_price - pos.entry_price) * filled_qty if pos.entry_price else 0

            entry_price = pos.entry_price
            entry_time = pos.entry_time

            # Always remove: VBO sells the full tracked position.
            # Any residual below DUST_THRESHOLD_KRW is exchange rounding and ignored.
            self.positions.remove(symbol)
            self._zero_balance_counts.pop(symbol, None)
            post_balance = self._get_balance_value("KRW", log_error=False) or 0.0
            slip = (
                self._measure_slippage("SELL", symbol, quote, fill_price, filled_qty)
                if measured and quote
                else None
            )
            signal_data: dict[str, object] = {
                "entry_price": entry_price,
                "entry_time": entry_time,
                "exit_price": fill_price,
            }
            if signal is not None:
                signal_data["should_sell"] = signal.should_sell
            self._logger.log(
                Trade.sell(
                    order_id=order_uuid,
                    symbol=ticker,
                    price=fill_price,
                    qty=filled_qty,
                    amount=fill_price * filled_qty,
                    fee=fill_fee,
                    fee_currency="KRW",
                    signal_data=signal_data,
                    account_balance_krw=post_balance,
                    position_after={},
                    profit_pct=pnl_pct,
                    profit_krw=pnl_krw,
                    slippage=slip,
                )
            )

            log.info(
                f"[{self.name}] SELL {symbol}: {filled_qty:.8f} @ {fill_price:,.0f} ({pnl_pct:+.2f}%)"
            )
            send_telegram(
                f"🔴 <b>SELL</b> · {self.name} · {symbol}\n"
                f"{pnl_pct:+.2f}% · {pnl_krw:+,.0f} KRW\n"
                f"{filled_qty:.8f} @ {fill_price:,.0f}"
                f"{slippage.format_telegram(slip)}"
            )
            return True

        except Exception as e:
            log.error(f"[{self.name}] Sell error {symbol}: {e}")
            send_telegram_error(
                f"[{self.name}] Sell failed {symbol}: {e}",
                key=f"{self.name}:sell:{symbol}",
            )
            return False
