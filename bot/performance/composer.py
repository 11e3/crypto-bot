"""Tweet text composition.

Design principle: slow-changing metrics belong on the chart, not in the body.
The daily tweet body answers only one question: "what happened today?"

Exception: the backtest variant inverts this — the whole report is static
historical, so the body leads with the headline aggregate stats
(Total / CAGR / Sharpe / Max DD) rather than today's noise.
"""

from .metrics import DailySnapshot, MonthlySnapshot, TrackRecord


def _pct2(x: float) -> str:
    """+0.42% / -1.23% (two decimals for today's return)."""
    return f"{x * 100:+.2f}%"


def _pct1(x: float) -> str:
    """+2.1% / -3.2% (one decimal for aggregate periods)."""
    return f"{x * 100:+.1f}%"


def daily_text(snap: DailySnapshot) -> str:
    return (
        f"Today: {_pct2(snap.today_return)}\n"
        f"MTD: {_pct1(snap.mtd_return)} | YTD: {_pct1(snap.ytd_return)}\n"
        f"DD from peak: {_pct1(snap.dd_from_peak)}"
    )


def monthly_text(snap: MonthlySnapshot) -> str:
    month_label = snap.as_of.strftime("%B %Y")
    return (
        f"{month_label} closed.\nMonth: {_pct1(snap.month_return)}\nYTD: {_pct1(snap.ytd_return)}"
    )


def backtest_text(tr: TrackRecord) -> str:
    return (
        f"[BACKTEST] {tr.inception.isoformat()} → {tr.as_of.isoformat()}\n"
        f"Total: {_pct1(tr.total_return)}\n"
        f"CAGR: {_pct1(tr.cagr)} | Sharpe: {tr.sharpe:.2f}\n"
        f"Max DD: {_pct1(tr.max_dd)}"
    )
