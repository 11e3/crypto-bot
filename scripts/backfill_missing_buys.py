#!/usr/bin/env python3
"""Backfill BUY rows lost to the numpy-bool JSON serialization crash.

Between 2026-05-14 (deploy of the rich trade schema) and the fix, every
successful direct buy crashed inside Trade.buy() AFTER the order filled:
json.dumps(signal_data) rejected numpy.bool from Signal.can_buy. The
position was tracked, but the trade row never reached the CSV log.

This script reconstructs the missing BUY rows from two sources:

1. SELL rows already in the CSVs — their signal_data carries entry_price
   and entry_time, and the sold qty equals the buy fill qty (KRW-market
   fees are charged in KRW, not coin).
2. positions.json — open positions whose entry has no BUY row yet
   (only present on the bot host; the logs backup excludes it).

Reconstructed rows are appended via TradeLogger, so old-schema files are
rotated exactly as the bot would have done. Idempotent: rows that already
exist (same symbol within MATCH_WINDOW_SEC of the entry time) are skipped.

Known-unknowable fields are marked in the row itself:
  order_id = "unknown"           (recoverable from Upbit order history)
  fee      = amount * 0.05%      (Upbit standard KRW-market fee, estimated)
  account_balance_krw = 0.0      (post-fill balance was never captured)
  notes    explains the reconstruction

Usage:
  python scripts/backfill_missing_buys.py [--root DIR] [--dry-run]

  --root: directory containing logs/<account>/ (default: repo root on the
          bot host, or a checkout of the logs repo). positions.json is
          used when present under logs/<account>/.
"""

import argparse
import csv
import importlib.util
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _load_logger_module():
    """Load bot/logger.py directly, bypassing bot/__init__.py.

    The package __init__ imports the whole bot (pyupbit, pandas, ...),
    which is only installed inside the container. logger.py itself is
    pure stdlib, so loading it standalone lets this script run on the
    bare host where the trade CSVs actually live.
    """
    path = Path(__file__).resolve().parent.parent / "bot" / "logger.py"
    spec = importlib.util.spec_from_file_location("_bot_logger", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_logger_mod = _load_logger_module()
STRATEGY_NAME = _logger_mod.STRATEGY_NAME
Trade = _logger_mod.Trade
TradeLogger = _logger_mod.TradeLogger

MATCH_WINDOW_SEC = 600.0
UPBIT_KRW_FEE_RATE = 0.0005

OLD_HEADER_PREFIX = ["timestamp", "date", "action", "symbol"]
# Columns this script actually reads from a rich-schema row. Matching on these
# rather than on the exact header keeps the script working across schema
# revisions (the rich schema gains columns over time, e.g. slippage).
RICH_SCHEMA_KEYS = frozenset({"timestamp", "side", "symbol", "qty", "signal_data"})


def _is_rich_schema(header: list[str]) -> bool:
    """True for the rich trade schema in any of its versions."""
    return RICH_SCHEMA_KEYS.issubset(header)


@dataclass(frozen=True)
class MissingBuy:
    """A buy known only from secondary evidence."""

    account: str
    symbol: str  # short form, e.g. "BTC"
    qty: float
    price: float
    entry_time: datetime  # tz-aware
    source: str  # "sell-row" or "positions.json"


def _parse_entry(raw: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else None


def _iter_trade_files(account_dir: Path) -> list[Path]:
    """Current trade CSVs only (rotated archives like trades_X.v1.csv are read-only history)."""
    return sorted(p for p in account_dir.glob("trades_*.csv") if len(p.suffixes) == 1)


def _read_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="") as f:
        reader = csv.reader(f)
        header = next(reader, None) or []
        dict_rows = [dict(zip(header, row, strict=False)) for row in reader]
    return header, dict_rows


def collect_from_sells(account: str, account_dir: Path) -> list[MissingBuy]:
    """Entry data recorded by new-schema SELL rows."""
    found: list[MissingBuy] = []
    for path in _iter_trade_files(account_dir):
        header, rows = _read_rows(path)
        if not _is_rich_schema(header):
            continue
        for row in rows:
            if row.get("side") != "SELL":
                continue
            try:
                sig = json.loads(row.get("signal_data") or "{}")
            except json.JSONDecodeError:
                continue
            entry_price = sig.get("entry_price")
            entry_time = _parse_entry(str(sig.get("entry_time", "")))
            if not isinstance(entry_price, (int, float)) or entry_time is None:
                continue
            try:
                qty = float(row["qty"])
            except (KeyError, ValueError):
                continue
            found.append(
                MissingBuy(
                    account=account,
                    symbol=row["symbol"].removeprefix("KRW-"),
                    qty=qty,
                    price=float(entry_price),
                    entry_time=entry_time,
                    source="sell-row",
                )
            )
    return found


def collect_from_positions(account: str, account_dir: Path) -> list[MissingBuy]:
    """Open positions tracked on the bot host (positions.json)."""
    path = account_dir / "positions.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    found: list[MissingBuy] = []
    for symbol, pos in data.items():
        if not isinstance(pos, dict):
            continue
        entry_time = _parse_entry(str(pos.get("entry_time", "")))
        qty = pos.get("quantity")
        price = pos.get("entry_price")
        if entry_time is None or not isinstance(qty, (int, float)):
            continue
        if not isinstance(price, (int, float)):
            continue
        found.append(
            MissingBuy(
                account=account,
                symbol=str(symbol),
                qty=float(qty),
                price=float(price),
                entry_time=entry_time,
                source="positions.json",
            )
        )
    return found


def _search_paths(path: Path, entry_time: datetime) -> list[Path]:
    """Every CSV that could hold this entry's BUY row.

    Two ways the row escapes the obvious file:
    * a schema change rotates the day's CSV to `<name>.vN.csv`, moving rows a
      previous run appended out of the current file;
    * `MATCH_WINDOW_SEC` spans UTC midnight, so an entry logged at 23:57Z can
      have its real row in the *next* day's file.
    """
    utc_day = entry_time.astimezone(timezone.utc)
    dates = {(utc_day + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in (-1, 0, 1)}
    found: list[Path] = []
    for date in sorted(dates):
        stem = f"trades_{date}"
        found.append(path.parent / f"{stem}.csv")
        found.extend(sorted(path.parent.glob(f"{stem}.v*.csv")))
    return found


def _already_backfilled(path: Path, candidate: MissingBuy) -> bool:
    """True when this entry is already logged in any file that could hold it."""
    return any(_file_has_buy(p, candidate) for p in _search_paths(path, candidate.entry_time))


def _file_has_buy(path: Path, candidate: MissingBuy) -> bool:
    """True when this one file already holds a BUY for this entry (either schema)."""
    if not path.exists():
        return False
    header, rows = _read_rows(path)
    if header[: len(OLD_HEADER_PREFIX)] == OLD_HEADER_PREFIX:
        side_key, symbol_key, symbol_val = "action", "symbol", candidate.symbol
    elif _is_rich_schema(header):
        side_key, symbol_key, symbol_val = "side", "symbol", f"KRW-{candidate.symbol}"
    else:
        return False
    for row in rows:
        if row.get(side_key) != "BUY" or row.get(symbol_key) != symbol_val:
            continue
        try:
            ts = datetime.fromisoformat(row["timestamp"])
        except (KeyError, ValueError):
            continue
        if ts.tzinfo is None:
            continue
        if abs((ts - candidate.entry_time).total_seconds()) <= MATCH_WINDOW_SEC:
            return True
    return False


def _dedupe(candidates: list[MissingBuy]) -> list[MissingBuy]:
    """positions.json wins over sell-row evidence for the same entry."""
    ranked = sorted(
        candidates,
        key=lambda c: (c.entry_time, 0 if c.source == "positions.json" else 1),
    )
    kept: list[MissingBuy] = []
    for cand in ranked:
        duplicate = any(
            k.symbol == cand.symbol
            and abs((k.entry_time - cand.entry_time).total_seconds()) <= MATCH_WINDOW_SEC
            for k in kept
        )
        if not duplicate:
            kept.append(cand)
    return kept


def _to_trade(candidate: MissingBuy) -> Trade:
    utc = candidate.entry_time.astimezone(timezone.utc)
    amount = candidate.price * candidate.qty
    return Trade(
        timestamp=utc.isoformat(timespec="seconds"),
        date=utc.strftime("%Y-%m-%d"),
        order_id="unknown",
        strategy_name=STRATEGY_NAME,
        strategy_version="unknown",
        symbol=f"KRW-{candidate.symbol}",
        side="BUY",
        order_type="market",
        price=candidate.price,
        qty=candidate.qty,
        amount=amount,
        fee=amount * UPBIT_KRW_FEE_RATE,
        fee_currency="KRW",
        signal_data=json.dumps({"reconstructed": True, "source": candidate.source}, sort_keys=True),
        account_balance_krw=0.0,
        position_after=json.dumps(
            {"avg_price": candidate.price, "qty": candidate.qty}, sort_keys=True
        ),
        is_live=True,
        notes=(
            "reconstructed: BUY row lost to numpy-bool json crash; "
            "fee estimated at 0.05%, order_id/balance not recoverable"
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="directory containing logs/<account>/")
    parser.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = parser.parse_args()

    root = Path(args.root).resolve()
    logs_dir = root / "logs"
    if not logs_dir.is_dir():
        print(f"no logs/ directory under {root}", file=sys.stderr)
        return 1

    # TradeLogger resolves logs/<account>/ against the CWD.
    os.chdir(root)

    appended = 0
    for account_dir in sorted(p for p in logs_dir.iterdir() if p.is_dir()):
        account = account_dir.name
        candidates = _dedupe(
            collect_from_sells(account, account_dir) + collect_from_positions(account, account_dir)
        )
        logger = TradeLogger(account)
        for cand in candidates:
            target = logger._get_path(cand.entry_time.astimezone(timezone.utc).strftime("%Y-%m-%d"))
            if _already_backfilled(target, cand):
                continue
            print(
                f"[{account}] missing BUY {cand.symbol}: {cand.qty:.8f} @ {cand.price:,.0f} "
                f"({cand.entry_time.isoformat()}, via {cand.source})"
            )
            if not args.dry_run:
                logger.log(_to_trade(cand))
            appended += 1

    verb = "would append" if args.dry_run else "appended"
    print(f"{verb} {appended} row(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
