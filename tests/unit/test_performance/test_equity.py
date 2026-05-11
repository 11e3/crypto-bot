"""Tests for bot.performance.equity."""

import csv
from datetime import date
from pathlib import Path

import pytest

from bot.performance.equity import EquityPoint, append_snapshot, load


def _write_csv(path: Path, rows: list[tuple[str, float]]) -> None:
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "equity"])
        for d, e in rows:
            w.writerow([d, e])


class TestLoad:
    def test_returns_sorted_by_date(self, temp_dir: Path) -> None:
        p = temp_dir / "eq.csv"
        _write_csv(p, [("2024-01-03", 110.0), ("2024-01-01", 100.0), ("2024-01-02", 105.0)])
        points = load(p)
        assert [pt.date for pt in points] == [
            date(2024, 1, 1),
            date(2024, 1, 2),
            date(2024, 1, 3),
        ]
        assert points[0].equity == 100.0

    def test_missing_file_raises(self, temp_dir: Path) -> None:
        with pytest.raises(FileNotFoundError):
            load(temp_dir / "nope.csv")

    def test_invalid_header_raises(self, temp_dir: Path) -> None:
        p = temp_dir / "bad.csv"
        p.write_text("foo,bar\n1,2\n")
        with pytest.raises(ValueError):
            load(p)

    def test_skips_blank_rows(self, temp_dir: Path) -> None:
        p = temp_dir / "eq.csv"
        p.write_text("date,equity\n2024-01-01,100\n,\n2024-01-02,105\n")
        points = load(p)
        assert len(points) == 2


class TestAppendSnapshot:
    def test_creates_new_file(self, temp_dir: Path) -> None:
        p = temp_dir / "eq.csv"
        append_snapshot(100.0, snapshot_date=date(2024, 1, 1), path=p)
        assert load(p) == [EquityPoint(date(2024, 1, 1), 100.0)]

    def test_replaces_same_date(self, temp_dir: Path) -> None:
        """Idempotent: re-running on the same day overwrites, not duplicates."""
        p = temp_dir / "eq.csv"
        append_snapshot(100.0, snapshot_date=date(2024, 1, 1), path=p)
        append_snapshot(101.5, snapshot_date=date(2024, 1, 1), path=p)
        points = load(p)
        assert len(points) == 1
        assert points[0].equity == 101.5

    def test_sorts_after_append(self, temp_dir: Path) -> None:
        p = temp_dir / "eq.csv"
        append_snapshot(100.0, snapshot_date=date(2024, 1, 2), path=p)
        append_snapshot(99.0, snapshot_date=date(2024, 1, 1), path=p)
        points = load(p)
        assert [pt.date for pt in points] == [date(2024, 1, 1), date(2024, 1, 2)]

    def test_atomic_no_partial_on_existing(self, temp_dir: Path) -> None:
        p = temp_dir / "eq.csv"
        append_snapshot(100.0, snapshot_date=date(2024, 1, 1), path=p)
        # A tmp file should not linger after success.
        assert not (temp_dir / "eq.csv.tmp").exists()
