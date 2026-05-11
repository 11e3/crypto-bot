"""Tweet text composition.

Design principle: slow-changing metrics belong on the chart, not in the body.
The daily tweet body answers only one question: "what happened today?"
"""

from .metrics import DailySnapshot, MonthlySnapshot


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
