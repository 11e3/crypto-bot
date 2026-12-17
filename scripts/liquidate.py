#!/usr/bin/env python3
"""Liquidate all coins to KRW across all accounts.

Usage:
    python liquidate.py           # Dry run (show what would be sold)
    python liquidate.py --execute # Actually sell
"""

import os
import sys

try:
    import pyupbit

    from bot import load_env
    from bot.logger import Trade, TradeLogger
    from bot.upbit_http import signed_get
except ImportError as e:
    print(f"Import error: {e}")
    sys.exit(1)

DRY_RUN = "--execute" not in sys.argv


def get_accounts() -> list[tuple[str, pyupbit.Upbit]]:
    """Load all accounts from env."""
    accounts = []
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
            print(f"Skipping ACCOUNT_{i}: incomplete credentials")
            continue
        accounts.append((name, pyupbit.Upbit(key, secret)))
    return accounts


def _log_manual_sell(
    trade_logger: TradeLogger,
    api: pyupbit.Upbit,
    ticker: str,
    order_uuid: str,
    fallback_price: float,
    fallback_qty: float,
) -> None:
    """Record a manual liquidation in the standard trade CSV.

    Reuses the bot's `Trade` schema so backtest/track-record tooling
    sees manual sells distinguished only by `notes="manual liquidation"`.
    Best-effort: fee and exact fill values come from a follow-up
    get_order; falls back to caller's pre-sell estimates if that fails.
    """
    import time as _time

    fill_price, fill_qty, fill_fee = fallback_price, fallback_qty, 0.0
    try:
        _time.sleep(0.5)
        info = signed_get(api, "order", {"uuid": order_uuid})
        if isinstance(info, dict) and info.get("state") in ("done", "cancel"):
            paid_fee = float(info.get("paid_fee", 0) or 0)
            trades = info.get("trades", [])
            if isinstance(trades, list) and trades:
                krw = sum(float(t.get("funds", 0) or 0) for t in trades if isinstance(t, dict))
                qty = sum(float(t.get("volume", 0) or 0) for t in trades if isinstance(t, dict))
                if qty > 0:
                    fill_price, fill_qty = krw / qty, qty
            fill_fee = paid_fee
    except Exception as e:
        print(f"  (fee/fill lookup failed: {e})")

    try:
        krw_balance = float(api.get_balance("KRW") or 0)
    except Exception:
        krw_balance = 0.0

    trade_logger.log(
        Trade.sell(
            order_id=order_uuid,
            symbol=ticker,
            price=fill_price,
            qty=fill_qty,
            amount=fill_price * fill_qty,
            fee=fill_fee,
            fee_currency="KRW",
            signal_data={"manual": True},
            account_balance_krw=krw_balance,
            position_after={},
            profit_pct=0.0,  # entry price unknown to liquidate.py
            profit_krw=0.0,
            notes="manual liquidation",
        )
    )


def liquidate_account(name: str, api: pyupbit.Upbit) -> float:
    """Sell all coins in account. Returns total KRW value."""
    total = 0.0
    trade_logger = TradeLogger(name) if not DRY_RUN else None
    try:
        balances = api.get_balances()
    except Exception as e:
        print(f"  Error getting balances: {e}")
        return 0.0

    if not isinstance(balances, list):
        print(f"  Invalid response: {balances}")
        return 0.0

    for bal in balances:
        if not isinstance(bal, dict):
            continue
        currency = bal.get("currency")
        if not currency or currency == "KRW":
            continue

        try:
            amount = float(bal.get("balance", 0) or 0)
        except (TypeError, ValueError):
            print(f"  {currency}: invalid balance, skip")
            continue
        if amount <= 0:
            continue

        ticker = f"KRW-{currency}"
        try:
            price = pyupbit.get_current_price(ticker)
        except Exception:
            price = None
        if not price:
            print(f"  {currency}: no KRW market, skip")
            continue

        value = amount * price
        if value < 5000:
            print(f"  {currency}: {value:,.0f} KRW (< 5000, skip)")
            continue

        if DRY_RUN:
            print(f"  {currency}: {amount:.8f} × {price:,.0f} = {value:,.0f} KRW")
            total += value
        else:
            print(f"  {currency}: selling {amount:.8f} @ {price:,.0f}...", end=" ")
            try:
                result = api.sell_market_order(ticker, amount)
            except Exception as e:
                print(f"ERROR: {e}")
                continue
            if result and isinstance(result, dict) and "uuid" in result:
                print("OK")
                total += value
                if trade_logger is not None:
                    _log_manual_sell(
                        trade_logger,
                        api,
                        ticker,
                        result["uuid"],
                        fallback_price=price,
                        fallback_qty=amount,
                    )
            else:
                print(f"FAILED: {result}")

    return total


def main():
    load_env()
    accounts = get_accounts()

    if not accounts:
        print("No accounts configured")
        sys.exit(1)

    mode = "DRY RUN" if DRY_RUN else "EXECUTING"
    print(f"=== {mode} === ({len(accounts)} accounts)\n")

    grand_total = 0.0
    for name, api in accounts:
        print(f"[{name}]")
        total = liquidate_account(name, api)
        if total > 0:
            print(f"  → {total:,.0f} KRW\n")
        else:
            print("  → nothing to sell\n")
        grand_total += total

    print(f"Total: {grand_total:,.0f} KRW")
    if DRY_RUN:
        print("\nRun with --execute to actually sell")


if __name__ == "__main__":
    main()
