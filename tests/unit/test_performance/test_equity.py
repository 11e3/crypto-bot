"""Tests for bot.performance.equity."""

import csv
from datetime import date
from pathlib import Path

import pytest

from bot.performance.equity import (
    EquityPoint,
    Flow,
    append_snapshot,
    load,
    load_flows,
    merge_flows,
    save_flows,
)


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


class TestLoadFlows:
    def test_missing_file_returns_empty(self, temp_dir: Path) -> None:
        assert load_flows(temp_dir / "missing.csv") == []

    def test_invalid_header_raises(self, temp_dir: Path) -> None:
        p = temp_dir / "bad.csv"
        p.write_text("foo,bar\n1,2\n")
        with pytest.raises(ValueError):
            load_flows(p)

    def test_loads_sorted_by_date(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        p.write_text(
            "date,flow_krw,note,upbit_uuid\n"
            "2024-06-20,-2000000,withdraw,u2\n"
            "2024-03-15,5000000,deposit,u1\n"
        )
        flows = load_flows(p)
        assert [f.date for f in flows] == [date(2024, 3, 15), date(2024, 6, 20)]
        assert flows[0].flow == 5_000_000
        assert flows[1].flow == -2_000_000

    def test_handles_missing_optional_columns(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        p.write_text("date,flow_krw\n2024-01-01,1000\n")
        flows = load_flows(p)
        assert flows == [Flow(date(2024, 1, 1), 1000.0, "", "")]


class TestSaveFlowsRoundTrip:
    def test_round_trip(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        flows = [
            Flow(date(2024, 3, 15), 5_000_000.0, "deposit", "u1"),
            Flow(date(2024, 6, 20), -2_000_000.0, "withdraw", "u2"),
        ]
        save_flows(flows, p)
        loaded = load_flows(p)
        assert loaded == flows


class TestMergeFlows:
    def test_dedupes_by_uuid(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        existing = [Flow(date(2024, 3, 15), 5_000_000.0, "deposit", "u1")]
        save_flows(existing, p)
        # Same uuid → dedup, different uuid → add.
        added = merge_flows(
            [
                Flow(date(2024, 3, 15), 5_000_000.0, "dup", "u1"),
                Flow(date(2024, 6, 20), -1_000_000.0, "new", "u2"),
            ],
            p,
        )
        assert added == 1
        flows = load_flows(p)
        assert len(flows) == 2
        assert {f.upbit_uuid for f in flows} == {"u1", "u2"}

    def test_manual_entries_stack(self, temp_dir: Path) -> None:
        """Two manual entries (empty uuid) on the same date should both persist."""
        p = temp_dir / "flows.csv"
        added1 = merge_flows([Flow(date(2024, 1, 1), 1000.0, "a", "")], p)
        added2 = merge_flows([Flow(date(2024, 1, 1), 2000.0, "b", "")], p)
        assert added1 == 1
        assert added2 == 1
        assert len(load_flows(p)) == 2

    def test_zero_new_is_noop(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        save_flows([Flow(date(2024, 1, 1), 100.0, "x", "u1")], p)
        added = merge_flows([Flow(date(2024, 1, 1), 100.0, "dup", "u1")], p)
        assert added == 0
