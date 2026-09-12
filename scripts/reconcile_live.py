#!/usr/bin/env python3
"""Reconcile live trades against a bot-faithful backtest, trade by trade.

Answers "is live underperformance execution or regime?". The backtest replays
the live rules (signals from bot/market.py, the opening-sell-then-buy loop from
bot/bot.py) on Upbit daily candles with the parameters in .env, then matches
every live round trip to the backtest trade with the same (symbol, entry day):

  matched  both took the trade -> any P&L gap is execution (fill vs target/open)
  MISSED   backtest only       -> live skipped a signal (downtime, bug, buy block)
  EXTRA    live only           -> live traded without a signal (bug, manual trade)

If live ~= backtest, a bad stretch is the strategy meeting its regime; if they
diverge, the breakdown says where. Per-trade returns are divided by the number
of symbols to approximate portfolio %p (1/N sizing, no compounding) — enough to
locate a gap, not a replacement for the equity curve.

Meant to run monthly. Exits 1 when the latest rolling 3-month live-minus-
backtest gap exceeds --threshold, so a cron wrapper can alert on it.

Usage:
  python scripts/reconcile_live.py [--logs DIR] [--account NAME ...]
                                   [--since YYYY-MM-DD] [--threshold 3.0]

  --logs:    directory holding <account>/trades_*.csv. Default "logs" (the bot
             host checkout); elsewhere, point it at <crypto-bot-logs>/logs.
  --account: default every account directory found under --logs.
  --since:   first entry day to reconcile. Default 120 days ago.
"""

import argparse
import csv
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pyupbit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # run from anywhere, installed or not

from bot.config import get_config, load_env  # noqa: E402

STATUS = {"both": "matched", "left_only": "MISSED", "right_only": "EXTRA"}


@dataclass(frozen=True)
class Params:
    symbols: tuple[str, ...]
    ma_short: int
    btc_ma: int
    noise_ratio: float
    fee: float


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def trading_day(ts: pd.Timestamp) -> pd.Timestamp:
    """KST trading day of a fill. The day turns at 09:00 KST == 00:00 UTC."""
    if ts.tzinfo is None:  # oldest trade schema wrote naive server time (KST)
        ts = ts.tz_localize("Asia/Seoul")
    return ts.tz_convert("UTC").tz_localize(None).normalize()


def current_trading_day() -> pd.Timestamp:
    return pd.Timestamp(datetime.now(timezone.utc).date())


# ---------------------------------------------------------------------------
# Backtest
# ---------------------------------------------------------------------------


def fetch_daily(symbol: str, count: int) -> pd.DataFrame:
    """Completed daily candles indexed by trading day (today's forming candle dropped)."""
    df = pyupbit.get_ohlcv(f"KRW-{symbol}", interval="day", count=count)
    if df is None or df.empty:
        raise RuntimeError(f"No OHLCV for {symbol}")
    df.index = pd.DatetimeIndex(df.index).normalize()
    return df[df.index < current_trading_day()]


def build_signals(df: pd.DataFrame, btc: pd.DataFrame, p: Params) -> pd.DataFrame:
    """Per-day signals exactly as DailySignals computes them at that day's 09:00."""
    prev_range = (df["high"] - df["low"]).shift(1)
    ema = df["close"].ewm(span=p.ma_short, adjust=False).mean()
    btc_sma = btc["close"].rolling(p.btc_ma).mean()
    btc_bull = (btc["close"].shift(1) > btc_sma.shift(1)).reindex(df.index, fill_value=False)
    return pd.DataFrame(
        {
            "open": df["open"],
            "high": df["high"],
            "target": df["open"] + prev_range * p.noise_ratio,
            "can_buy": btc_bull.astype(bool),
            "should_sell": ~(df["close"].shift(1) > ema.shift(1)),
            "valid": prev_range > 0,
        },
        index=df.index,
    )


def backtest(sig: pd.DataFrame, symbol: str, fee: float) -> pd.DataFrame:
    """Opening sell first, then a breakout buy (same-day re-entry allowed), like the bot.

    Entries fill at the target, exits at the open. A position still held at the
    end is returned with a NaT exit so it can match a live position that is open too.
    """
    rows: list[dict[str, object]] = []
    entry: tuple[pd.Timestamp, float] | None = None
    for day, r in sig.iterrows():
        if entry is not None and r["should_sell"]:
            rows.append(_bt_row(symbol, entry, day, float(r["open"]), fee))
            entry = None
        if entry is None and r["can_buy"] and r["valid"] and r["high"] >= r["target"]:
            entry = (day, max(float(r["target"]), float(r["open"])))
    if entry is not None:
        rows.append(_bt_row(symbol, entry, pd.NaT, float("nan"), fee))
    cols = ["symbol", "entry_day", "exit_day", "entry_px", "exit_px", "net"]
    return pd.DataFrame(rows, columns=cols)


def _bt_row(
    symbol: str, entry: tuple[pd.Timestamp, float], exit_day: object, exit_px: float, fee: float
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "entry_day": entry[0],
        "exit_day": exit_day,
        "entry_px": entry[1],
        "exit_px": exit_px,
        "net": ((exit_px / entry[1]) * (1 - fee) ** 2 - 1) * 100,
    }


# ---------------------------------------------------------------------------
# Live
# ---------------------------------------------------------------------------


def _float(raw: str | None) -> float:
    try:
        return float(raw) if raw not in (None, "") else float("nan")
    except ValueError:
        return float("nan")


def load_fills(logs: Path, account: str) -> pd.DataFrame:
    """Every logged fill, across all three trade-log schemas and rotated archives."""
    rows = []
    for path in sorted((logs / account).glob("trades_*.csv")):
        with path.open(newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                price = float(r["price"])
                qty = float(r.get("qty") or r.get("quantity") or 0)
                amount = _float(r.get("amount"))
                rows.append(
                    {
                        "ts": pd.Timestamp(r["timestamp"]),
                        "symbol": r["symbol"].removeprefix("KRW-"),
                        "side": (r.get("side") or r.get("action") or "").upper(),
                        "price": price,
                        "qty": qty,
                        "amount": amount if amount == amount else price * qty,
                        "fee": _float(r.get("fee")),
                        "slip_krw": _float(r.get("slippage_krw")),
                    }
                )
    if not rows:
        return pd.DataFrame(
            columns=["ts", "symbol", "side", "price", "qty", "amount", "fee", "slip_krw"]
        )
    df = pd.DataFrame(rows)
    df["ts"] = df["ts"].map(lambda t: t if t.tzinfo else t.tz_localize("Asia/Seoul"))
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    # A rotated .vN archive and the fresh file can hold the same fill
    return df.drop_duplicates(subset=["ts", "symbol", "side", "qty"]).sort_values("ts")


def round_trips(fills: pd.DataFrame, fee: float) -> pd.DataFrame:
    """Pair BUY -> SELL per symbol. Returns are per unit, so a sell that also
    liquidates manually bought coins does not distort the bot's trade."""
    rows: list[dict[str, object]] = []
    for symbol, g in fills.groupby("symbol"):
        buy: dict[str, float] | None = None
        entry_ts = None
        for r in g.itertuples():
            fee_rate = r.fee / r.amount if r.fee == r.fee and r.amount else fee
            if r.side == "BUY":
                if buy is None:
                    buy = {
                        "px": r.price,
                        "qty": r.qty,
                        "fee_rate": fee_rate,
                        "fee": 0.0,
                        "slip": 0.0,
                    }
                    entry_ts = r.ts
                else:  # a second fill into the same position: average it in
                    qty = buy["qty"] + r.qty
                    buy["px"] = (buy["px"] * buy["qty"] + r.price * r.qty) / qty
                    buy["qty"] = qty
                buy["fee"] += r.price * r.qty * fee_rate
                buy["slip"] += r.slip_krw if r.slip_krw == r.slip_krw else 0.0
            elif r.side == "SELL" and buy is not None:
                rows.append(
                    {
                        "symbol": symbol,
                        "entry_ts": entry_ts,
                        "exit_ts": r.ts,
                        "entry_px": buy["px"],
                        "exit_px": r.price,
                        "qty": buy["qty"],
                        "net": (r.price * (1 - fee_rate) / (buy["px"] * (1 + buy["fee_rate"])) - 1)
                        * 100,
                        "gross_krw": (r.price - buy["px"]) * buy["qty"],
                        "fee_krw": buy["fee"] + r.price * buy["qty"] * fee_rate,
                        "slip_krw": buy["slip"] + (r.slip_krw if r.slip_krw == r.slip_krw else 0.0),
                    }
                )
                buy = None
        if buy is not None:
            rows.append({"symbol": symbol, "entry_ts": entry_ts, "exit_ts": pd.NaT,
                         "entry_px": buy["px"], "qty": buy["qty"]})  # fmt: skip
    t = pd.DataFrame(
        rows,
        columns=["symbol", "entry_ts", "exit_ts", "entry_px", "exit_px", "qty", "net",
                 "gross_krw", "fee_krw", "slip_krw"],
    )  # fmt: skip
    t["entry_day"] = t["entry_ts"].map(trading_day)
    t["exit_day"] = t["exit_ts"].map(lambda x: trading_day(x) if pd.notna(x) else pd.NaT)
    return t


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


def match(bt: pd.DataFrame, live: pd.DataFrame) -> pd.DataFrame:
    m = bt.merge(
        live[["symbol", "entry_day", "exit_day", "entry_px", "exit_px", "net"]],
        on=["symbol", "entry_day"],
        how="outer",
        suffixes=("_bt", "_live"),
        indicator=True,
    )
    m["status"] = m["_merge"].astype(str).map(STATUS)
    # Still open on a side that took the trade: nothing realized to compare yet
    m["open"] = (m["entry_px_bt"].notna() & m["exit_day_bt"].isna()) | (
        m["entry_px_live"].notna() & m["exit_day_live"].isna()
    )
    m["entry_gap%"] = (m["entry_px_live"] / m["entry_px_bt"] - 1) * 100
    m["exit_gap%"] = (m["exit_px_live"] / m["exit_px_bt"] - 1) * 100
    m["month"] = m["exit_day_bt"].fillna(m["exit_day_live"]).dt.to_period("M")
    return m.drop(columns="_merge").sort_values(["entry_day", "symbol"], ignore_index=True)


def monthly_gap(m: pd.DataFrame, n_symbols: int) -> pd.DataFrame:
    """Live-minus-backtest in approximate portfolio %p, split by cause, per exit month."""
    closed = m[~m["open"] & m["month"].notna()]
    bt = closed["net_bt"].fillna(0) / n_symbols
    live = closed["net_live"].fillna(0) / n_symbols
    parts = pd.DataFrame(
        {
            "month": closed["month"],
            "backtest": bt,
            "live": live,
            "missed": -bt.where(closed["status"] == "MISSED", 0.0),
            "extra": live.where(closed["status"] == "EXTRA", 0.0),
            "execution": (live - bt).where(closed["status"] == "matched", 0.0),
        }
    )
    g = parts.groupby("month").sum()
    if g.empty:
        return g
    g = g.reindex(pd.period_range(g.index.min(), g.index.max(), freq="M"), fill_value=0.0)
    g["gap"] = g["live"] - g["backtest"]
    g["gap_3m"] = g["gap"].rolling(3, min_periods=1).sum()
    return g


def report(account: str, m: pd.DataFrame, live: pd.DataFrame, p: Params, threshold: float) -> bool:
    """Print one account's reconciliation. Returns True when the 3-month gap breaches."""
    print(f"\n{'=' * 90}\n[{account}]  entries since {m['entry_day'].min():%Y-%m-%d}\n{'=' * 90}")
    cols = ["symbol", "entry_day", "status", "exit_day_bt", "exit_day_live", "net_bt",
            "net_live", "entry_gap%", "exit_gap%"]  # fmt: skip
    table = m[cols].copy()
    table["entry_day"] = table["entry_day"].dt.strftime("%m-%d")
    for side in ("bt", "live"):
        took = m[f"entry_px_{side}"].notna()
        exit_day = table[f"exit_day_{side}"].dt.strftime("%m-%d")
        table[f"exit_day_{side}"] = exit_day.where(took, "-").fillna("open")
    print(table.to_string(index=False, float_format=lambda x: f"{x:+.2f}"))

    ok = m[(m["status"] == "matched") & ~m["open"] & (m["exit_day_bt"] == m["exit_day_live"])]
    counts = m[~m["open"]]["status"].value_counts()
    print(
        f"\nclosed trades: matched {counts.get('matched', 0)} · MISSED {counts.get('MISSED', 0)} "
        f"· EXTRA {counts.get('EXTRA', 0)}  | same-day matches: entry gap "
        f"{ok['entry_gap%'].mean():+.3f}% · exit gap {ok['exit_gap%'].mean():+.3f}%"
    )

    g = monthly_gap(m, len(p.symbols))
    print(f"\nMonthly, approx. portfolio %p (per-trade net / {len(p.symbols)} symbols):")
    print(g.to_string(float_format=lambda x: f"{x:+.2f}"))

    closed = live.dropna(subset=["net"])
    closed = closed[closed["entry_day"] >= m["entry_day"].min()]
    if len(closed):
        wins, losses = closed[closed["net"] > 0]["net"], closed[closed["net"] <= 0]["net"]
        payoff = wins.mean() / -losses.mean() if len(wins) and len(losses) else float("nan")
        print(
            f"\nlive: N={len(closed)} win {len(wins) / len(closed) * 100:.1f}% · avg win "
            f"{wins.mean():+.2f}% · avg loss {losses.mean():+.2f}% · payoff {payoff:.2f}"
            f"\n      gross {closed['gross_krw'].sum():+,.0f} KRW · fees {closed['fee_krw'].sum():,.0f}"
            f" KRW · measured slippage {closed['slip_krw'].sum():,.0f} KRW"
        )

    latest = float(g["gap_3m"].iloc[-1]) if len(g) else 0.0
    breach = abs(latest) > threshold
    flag = "BREACH — check execution/bugs" if breach else "ok"
    print(f"\nrolling 3-month gap {latest:+.2f}%p (threshold ±{threshold:.1f}%p): {flag}")
    return breach


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--logs", type=Path, default=Path("logs"))
    ap.add_argument("--account", action="append")
    ap.add_argument("--since", type=pd.Timestamp)
    ap.add_argument("--threshold", type=float, default=3.0)
    args = ap.parse_args()

    load_env(str(ROOT / ".env"))
    cfg = get_config()
    p = Params(cfg.symbols, cfg.ma_short, cfg.btc_ma, cfg.noise_ratio, cfg.FEE)
    since = args.since or current_trading_day() - timedelta(days=120)
    accounts = args.account or sorted(
        d.name for d in args.logs.iterdir() if d.is_dir() and any(d.glob("trades_*.csv"))
    )
    if not accounts:
        print(f"No trade logs under {args.logs}")
        return 1
    print(
        f"Params: {','.join(p.symbols)} · K={p.noise_ratio} · exit EMA{p.ma_short} · "
        f"entry BTC>SMA{p.btc_ma} · fee {p.fee * 100:.2f}%/side"
    )

    # Warm-up before `since`: the SMA needs btc_ma bars, and the simulated position
    # state has to be settled by then to line up with live positions carried in.
    count = (current_trading_day() - since).days + p.btc_ma + 60
    btc = fetch_daily("BTC", count)
    bt = pd.concat(
        [backtest(build_signals(fetch_daily(s, count), btc, p), s, p.fee) for s in p.symbols],
        ignore_index=True,
    )
    bt = bt[bt["entry_day"] >= since]

    breach = False
    for account in accounts:
        live = round_trips(load_fills(args.logs, account), p.fee)
        live = live[live["entry_day"] >= since]
        breach |= report(account, match(bt, live), live, p, args.threshold)
    return 1 if breach else 0


if __name__ == "__main__":
    sys.exit(main())
