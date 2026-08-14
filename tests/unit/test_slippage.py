"""Tests for bot.slippage module."""

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from bot import slippage


def _utc_date(days_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _write_trades(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["date", "side", "slippage_pct", "slippage_krw"]
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(rows)


class TestMeasure:
    """Sign convention: positive is always the adverse direction."""

    def test_buy_above_reference_is_adverse(self) -> None:
        slip = slippage.measure("BUY", reference_price=100.0, fill_price=101.0, qty=2.0)

        assert slip is not None
        assert slip.pct == pytest.approx(1.0)
        assert slip.krw == pytest.approx(2.0)

    def test_buy_below_reference_is_favorable(self) -> None:
        slip = slippage.measure("BUY", reference_price=100.0, fill_price=99.0, qty=2.0)

        assert slip is not None
        assert slip.pct == pytest.approx(-1.0)
        assert slip.krw == pytest.approx(-2.0)

    def test_sell_below_reference_is_adverse(self) -> None:
        slip = slippage.measure("SELL", reference_price=100.0, fill_price=99.0, qty=2.0)

        assert slip is not None
        assert slip.pct == pytest.approx(1.0)
        assert slip.krw == pytest.approx(2.0)

    def test_sell_above_reference_is_favorable(self) -> None:
        slip = slippage.measure("SELL", reference_price=100.0, fill_price=101.0, qty=2.0)

        assert slip is not None
        assert slip.pct == pytest.approx(-1.0)

    def test_keeps_both_prices(self) -> None:
        slip = slippage.measure("BUY", 100.0, 101.0, 1.0)

        assert slip is not None
        assert slip.reference_price == 100.0
        assert slip.fill_price == 101.0

    @pytest.mark.parametrize(
        ("ref", "fill", "qty"),
        [(0.0, 100.0, 1.0), (100.0, 0.0, 1.0), (100.0, 100.0, 0.0), (-1.0, 100.0, 1.0)],
    )
    def test_returns_none_on_unusable_inputs(self, ref: float, fill: float, qty: float) -> None:
        assert slippage.measure("BUY", ref, fill, qty) is None


class TestRecentStats:
    """Aggregation over the per-account trade CSVs."""

    def test_aggregates_per_side(self, temp_dir: Path) -> None:
        _write_trades(
            temp_dir / "acc1" / f"trades_{_utc_date()}.csv",
            [
                {"date": _utc_date(), "side": "BUY", "slippage_pct": "0.10", "slippage_krw": "100"},
                {"date": _utc_date(), "side": "BUY", "slippage_pct": "0.30", "slippage_krw": "300"},
                {"date": _utc_date(), "side": "SELL", "slippage_pct": "0.20", "slippage_krw": "50"},
            ],
        )

        stats = slippage.recent_stats(["acc1"], days=30, log_root=temp_dir)

        assert stats["BUY"].fills == 2
        assert stats["BUY"].avg_pct == pytest.approx(0.20)
        assert stats["BUY"].worst_pct == pytest.approx(0.30)
        assert stats["BUY"].total_krw == pytest.approx(400)
        assert stats["SELL"].fills == 1

    def test_combines_multiple_accounts(self, temp_dir: Path) -> None:
        for account in ("acc1", "acc2"):
            _write_trades(
                temp_dir / account / f"trades_{_utc_date()}.csv",
                [
                    {
                        "date": _utc_date(),
                        "side": "BUY",
                        "slippage_pct": "0.10",
                        "slippage_krw": "10",
                    }
                ],
            )

        stats = slippage.recent_stats(["acc1", "acc2"], days=30, log_root=temp_dir)

        assert stats["BUY"].fills == 2

    def test_skips_rows_without_slippage(self, temp_dir: Path) -> None:
        """Rows logged before slippage tracking existed must not count as zero."""
        _write_trades(
            temp_dir / "acc1" / f"trades_{_utc_date()}.csv",
            [
                {"date": _utc_date(), "side": "BUY", "slippage_pct": "", "slippage_krw": ""},
                {"date": _utc_date(), "side": "BUY", "slippage_pct": "0.40", "slippage_krw": "40"},
            ],
        )

        stats = slippage.recent_stats(["acc1"], days=30, log_root=temp_dir)

        assert stats["BUY"].fills == 1
        assert stats["BUY"].avg_pct == pytest.approx(0.40)

    def test_ignores_rows_outside_window(self, temp_dir: Path) -> None:
        old = _utc_date(60)
        _write_trades(
            temp_dir / "acc1" / f"trades_{old}.csv",
            [{"date": old, "side": "BUY", "slippage_pct": "5.0", "slippage_krw": "5000"}],
        )

        assert slippage.recent_stats(["acc1"], days=30, log_root=temp_dir) == {}

    def test_includes_rotated_archives(self, temp_dir: Path) -> None:
        """A schema change moves a whole day of measured rows into `.vN.csv`."""
        _write_trades(
            temp_dir / "acc1" / f"trades_{_utc_date()}.v1.csv",
            [{"date": _utc_date(), "side": "BUY", "slippage_pct": "9.0", "slippage_krw": "900"}],
        )

        stats = slippage.recent_stats(["acc1"], days=30, log_root=temp_dir)

        assert stats["BUY"].fills == 1

    def test_does_not_open_files_outside_the_window(self, temp_dir: Path) -> None:
        """The filename carries the date — a 30-day window must not read years of CSVs."""
        account_dir = temp_dir / "acc1"
        for days_ago in (0, 45, 400):
            date = _utc_date(days_ago)
            _write_trades(
                account_dir / f"trades_{date}.csv",
                [{"date": date, "side": "BUY", "slippage_pct": "0.10", "slippage_krw": "10"}],
            )

        opened = slippage._trade_files(temp_dir, "acc1", _utc_date(30))

        assert [p.name for p in opened] == [f"trades_{_utc_date()}.csv"]

    def test_missing_account_dir_is_empty(self, temp_dir: Path) -> None:
        assert slippage.recent_stats(["nope"], days=30, log_root=temp_dir) == {}

    def test_malformed_values_are_skipped(self, temp_dir: Path) -> None:
        _write_trades(
            temp_dir / "acc1" / f"trades_{_utc_date()}.csv",
            [{"date": _utc_date(), "side": "BUY", "slippage_pct": "n/a", "slippage_krw": "x"}],
        )

        assert slippage.recent_stats(["acc1"], days=30, log_root=temp_dir) == {}


class TestFormatting:
    """Presentation helpers used by the report and notifications."""

    def test_report_lines_empty_without_data(self) -> None:
        assert slippage.report_lines({}, 30) == []

    def test_report_lines_include_both_sides_and_cost(self) -> None:
        stats = {
            "BUY": slippage.SideStats(fills=2, avg_pct=0.2, worst_pct=0.3, total_krw=400.0),
            "SELL": slippage.SideStats(fills=1, avg_pct=0.1, worst_pct=0.1, total_krw=100.0),
        }

        text = "\n".join(slippage.report_lines(stats, 30))

        assert "Slippage 30d" in text
        assert "BUY +0.200% avg" in text
        assert "2 fills" in text
        assert "SELL +0.100% avg" in text
        assert "1 fill" in text and "1 fills" not in text
        # Positive = what slippage cost, matching the percentages above
        assert "cost +500 KRW" in text

    def test_format_telegram_is_blank_when_unmeasured(self) -> None:
        assert slippage.format_telegram(None) == ""

    def test_format_telegram_signs_cost_like_the_percentage(self) -> None:
        """Both numbers use the same convention: positive = adverse."""
        adverse = slippage.format_telegram(slippage.measure("BUY", 100.0, 101.0, 10.0))
        favorable = slippage.format_telegram(slippage.measure("BUY", 100.0, 99.0, 10.0))

        assert "+1.000%" in adverse and "cost +10 KRW" in adverse
        assert "-1.000%" in favorable and "cost -10 KRW" in favorable
