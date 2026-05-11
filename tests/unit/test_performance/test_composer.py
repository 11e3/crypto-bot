"""Tests for bot.performance.composer."""

from datetime import date

from bot.performance.composer import daily_text, monthly_text
from bot.performance.metrics import DailySnapshot, MonthlySnapshot


class TestDailyText:
    def test_matches_design_spec(self) -> None:
        snap = DailySnapshot(
            today_return=0.0042,
            mtd_return=0.021,
            ytd_return=0.143,
            dd_from_peak=-0.032,
            as_of=date(2026, 5, 11),
        )
        text = daily_text(snap)
        # Verbatim format from the design doc.
        assert text == ("Today: +0.42%\nMTD: +2.1% | YTD: +14.3%\nDD from peak: -3.2%")

    def test_negative_today(self) -> None:
        snap = DailySnapshot(
            today_return=-0.0123,
            mtd_return=-0.005,
            ytd_return=0.0,
            dd_from_peak=-0.01,
            as_of=date(2026, 5, 11),
        )
        assert "Today: -1.23%" in daily_text(snap)

    def test_at_ath_shows_zero_drawdown(self) -> None:
        snap = DailySnapshot(
            today_return=0.01,
            mtd_return=0.05,
            ytd_return=0.10,
            dd_from_peak=0.0,
            as_of=date(2026, 5, 11),
        )
        assert "DD from peak: +0.0%" in daily_text(snap)


class TestMonthlyText:
    def test_includes_month_and_ytd(self) -> None:
        snap = MonthlySnapshot(
            month_return=0.054,
            ytd_return=0.143,
            last_12m_returns=[],
            as_of=date(2026, 4, 30),
        )
        text = monthly_text(snap)
        assert "Month: +5.4%" in text
        assert "YTD: +14.3%" in text
        assert "April 2026" in text  # month-name label
