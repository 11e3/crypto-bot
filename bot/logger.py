"""Trade logging to CSV.

The schema is intentionally rich so each row stands on its own as evidence:

* timestamp + order_id  → cross-verifiable against the exchange's order history
* strategy_name + strategy_version  → ties the trade to a specific code revision
* signal_data  → captures the decision basis (target price, gate flags, etc.)
* account_balance_krw + position_after  → portfolio state immediately after fill
* fee / fee_currency  → real net P&L reconstruction
* reference_price + slippage_pct/krw  → execution quality of each market order
* is_live / notes  → distinguishes paper/live and manual interventions

On startup, if a same-day CSV exists with an outdated header, it is rotated
to `<name>.v1.csv` so the new file starts clean. Old data is preserved.
"""

import csv
import json
import logging
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # keep this module pure stdlib at runtime — see scripts/backfill_missing_buys.py
    from .slippage import Slippage

log = logging.getLogger("vbo")

STRATEGY_NAME = "VBO_v1.1"


def _resolve_strategy_version() -> str:
    """Short git SHA of the current checkout, or 'unknown' off-repo."""
    repo_root = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        sha = out.stdout.strip()
        if sha:
            return sha
    except (subprocess.SubprocessError, FileNotFoundError):
        pass
    return "unknown"


STRATEGY_VERSION = _resolve_strategy_version()


@dataclass
class Trade:
    """Single trade record (one row in the daily CSV)."""

    # Identification
    timestamp: str  # UTC ISO 8601, e.g. "2024-03-15T00:24:53+00:00"
    date: str  # UTC YYYY-MM-DD (used for CSV file routing)
    order_id: str  # Upbit order uuid
    strategy_name: str
    strategy_version: str

    # Content
    symbol: str  # Full ticker, e.g. "KRW-BTC"
    side: str  # "BUY" or "SELL"
    order_type: str  # "market" or "limit"
    price: float  # Fill price (volume-weighted across partial fills)
    qty: float  # Filled quantity
    amount: float  # price * qty, in KRW
    fee: float  # Fee paid
    fee_currency: str  # Typically "KRW" for KRW-market orders

    # Decision basis (JSON string — schema may evolve per strategy)
    signal_data: str

    # Post-trade portfolio state
    account_balance_krw: float  # KRW balance immediately after fill
    position_after: str  # JSON: {"qty": ..., "avg_price": ...} or "{}"

    # P&L (sell only)
    profit_pct: float | None = None
    profit_krw: float | None = None

    # Execution quality (see bot/slippage.py) — None when it couldn't be measured
    reference_price: float | None = None  # quoted price the order was sent against
    slippage_pct: float | None = None  # + = adverse (paid up on buy, sold down on sell)
    slippage_krw: float | None = None  # + = adverse, cost of this fill

    # Provenance
    is_live: bool = True
    notes: str = ""

    @staticmethod
    def _now_utc() -> tuple[str, str]:
        now = datetime.now(timezone.utc)
        return now.isoformat(timespec="seconds"), now.strftime("%Y-%m-%d")

    @classmethod
    def buy(  # noqa: PLR0913
        cls,
        *,
        order_id: str,
        symbol: str,
        price: float,
        qty: float,
        amount: float,
        fee: float,
        fee_currency: str,
        signal_data: dict[str, Any],
        account_balance_krw: float,
        position_after: dict[str, Any],
        order_type: str = "market",
        slippage: "Slippage | None" = None,
        is_live: bool = True,
        notes: str = "",
    ) -> "Trade":
        ts, date = cls._now_utc()
        return cls(
            timestamp=ts,
            date=date,
            order_id=order_id,
            strategy_name=STRATEGY_NAME,
            strategy_version=STRATEGY_VERSION,
            symbol=symbol,
            side="BUY",
            order_type=order_type,
            price=price,
            qty=qty,
            amount=amount,
            fee=fee,
            fee_currency=fee_currency,
            signal_data=json.dumps(signal_data, sort_keys=True),
            account_balance_krw=account_balance_krw,
            position_after=json.dumps(position_after, sort_keys=True),
            reference_price=slippage.reference_price if slippage else None,
            slippage_pct=slippage.pct if slippage else None,
            slippage_krw=slippage.krw if slippage else None,
            is_live=is_live,
            notes=notes,
        )

    @classmethod
    def sell(  # noqa: PLR0913
        cls,
        *,
        order_id: str,
        symbol: str,
        price: float,
        qty: float,
        amount: float,
        fee: float,
        fee_currency: str,
        signal_data: dict[str, Any],
        account_balance_krw: float,
        position_after: dict[str, Any],
        profit_pct: float,
        profit_krw: float,
        order_type: str = "market",
        slippage: "Slippage | None" = None,
        is_live: bool = True,
        notes: str = "",
    ) -> "Trade":
        ts, date = cls._now_utc()
        return cls(
            timestamp=ts,
            date=date,
            order_id=order_id,
            strategy_name=STRATEGY_NAME,
            strategy_version=STRATEGY_VERSION,
            symbol=symbol,
            side="SELL",
            order_type=order_type,
            price=price,
            qty=qty,
            amount=amount,
            fee=fee,
            fee_currency=fee_currency,
            signal_data=json.dumps(signal_data, sort_keys=True),
            account_balance_krw=account_balance_krw,
            position_after=json.dumps(position_after, sort_keys=True),
            profit_pct=profit_pct,
            profit_krw=profit_krw,
            reference_price=slippage.reference_price if slippage else None,
            slippage_pct=slippage.pct if slippage else None,
            slippage_krw=slippage.krw if slippage else None,
            is_live=is_live,
            notes=notes,
        )


class TradeLogger:
    """CSV trade logger.

    One file per UTC date per account: `logs/<account>/trades_<utc_date>.csv`.
    If a same-day file exists with an outdated header (older schema), it is
    rotated to `<name>.v1.csv` and a fresh file is created — keeps old data
    while preventing mid-file header/value drift.
    """

    FIELDS = [
        "timestamp",
        "date",
        "order_id",
        "strategy_name",
        "strategy_version",
        "symbol",
        "side",
        "order_type",
        "price",
        "qty",
        "amount",
        "fee",
        "fee_currency",
        "signal_data",
        "account_balance_krw",
        "position_after",
        "profit_pct",
        "profit_krw",
        "reference_price",
        "slippage_pct",
        "slippage_krw",
        "is_live",
        "notes",
    ]

    def __init__(self, account: str):
        self.account = account
        self.log_dir = Path(f"logs/{account}")
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def _get_path(self, date: str) -> Path:
        return self.log_dir / f"trades_{date}.csv"

    def _ensure_file(self, path: Path) -> None:
        """Create CSV with header if missing; rotate if header is outdated."""
        if path.exists():
            with path.open(newline="") as f:
                reader = csv.reader(f)
                header = next(reader, None)
            if header == self.FIELDS:
                return
            # Outdated schema — rotate so we don't write new rows into an
            # old-header file.
            archive = path.with_suffix(".v1.csv")
            # If a .v1.csv already exists (multiple restarts on the same day),
            # do not clobber it — pick the next free numbered suffix.
            if archive.exists():
                i = 2
                while True:
                    candidate = path.with_suffix(f".v{i}.csv")
                    if not candidate.exists():
                        archive = candidate
                        break
                    i += 1
            path.rename(archive)
            log.info(f"[{self.account}] Rotated outdated trade log to {archive.name}")

        with path.open("w", newline="") as f:
            csv.DictWriter(f, self.FIELDS).writeheader()

    def log(self, trade: Trade) -> None:
        """Append trade to date-specific CSV."""
        path = self._get_path(trade.date)
        self._ensure_file(path)
        with path.open("a", newline="") as f:
            csv.DictWriter(f, self.FIELDS).writerow(asdict(trade))
        log.info(f"[{self.account}] {trade.side} {trade.symbol} logged ({trade.order_id})")
