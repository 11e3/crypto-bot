"""Tests for bot.performance.flow_sync."""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

from bot.performance.equity import load_flows
from bot.performance.flow_sync import sync_flows


def _accepted_deposit(uuid: str, amount: str, done_at: str, fee: str = "0") -> dict:
    return {
        "type": "deposit",
        "uuid": uuid,
        "currency": "KRW",
        "state": "ACCEPTED",
        "created_at": done_at,
        "done_at": done_at,
        "amount": amount,
        "fee": fee,
        "transaction_type": "default",
    }


def _done_withdraw(uuid: str, amount: str, done_at: str, fee: str = "1000") -> dict:
    # A settled KRW withdrawal reports state DONE (not ACCEPTED, which is the
    # deposit-only terminal state).
    return {
        "type": "withdraw",
        "uuid": uuid,
        "currency": "KRW",
        "state": "DONE",
        "created_at": done_at,
        "done_at": done_at,
        "amount": amount,
        "fee": fee,
        "transaction_type": "default",
    }


def _api(deposits: list[dict] | None = None, withdraws: list[dict] | None = None) -> MagicMock:
    api = MagicMock()
    api.get_deposit_list.return_value = deposits or []
    api.get_withdraw_list.return_value = withdraws or []
    return api


class TestSyncFlows:
    def test_empty_inputs_no_changes(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        added = sync_flows([("acc1", _api())], path=p)
        assert added == 0
        assert not p.exists()

    def test_deposit_recorded_with_net_amount(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        api = _api(
            deposits=[
                _accepted_deposit("u-deposit-1", "5000000", "2024-03-15T11:24:53+09:00", fee="0")
            ]
        )
        added = sync_flows([("Main", api)], path=p)
        assert added == 1
        flows = load_flows(p)
        assert len(flows) == 1
        f = flows[0]
        # 2024-03-15 11:24 KST = 2024-03-15 02:24 UTC → date 2024-03-15
        assert f.date == date(2024, 3, 15)
        assert f.flow == 5_000_000.0
        assert "deposit" in f.note
        assert "Main" in f.note
        assert f.upbit_uuid == "u-deposit-1"

    def test_withdrawal_records_gross_outflow(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        api = _api(
            withdraws=[
                _done_withdraw("u-wd-1", "1000000", "2024-06-20T15:00:00+09:00", fee="1000")
            ]
        )
        added = sync_flows([("Main", api)], path=p)
        assert added == 1
        f = load_flows(p)[0]
        # amount + fee both leave the balance → −1,001,000
        assert f.flow == -1_001_000.0
        assert "withdraw" in f.note

    def test_withdrawal_not_done_is_skipped(self, temp_dir: Path) -> None:
        """Only DONE withdrawals settle; ACCEPTED is the deposit-only terminal
        state, so an ACCEPTED-stated withdrawal must NOT be recorded.

        Regression: the old filter required ACCEPTED for *both* flow types,
        which silently dropped every completed (DONE) withdrawal from flows.csv
        and biased reported returns downward.
        """
        p = temp_dir / "flows.csv"
        accepted_wd = {
            "type": "withdraw",
            "uuid": "u-wd-accepted",
            "currency": "KRW",
            "state": "ACCEPTED",
            "done_at": "2024-06-20T15:00:00+09:00",
            "amount": "1000000",
            "fee": "1000",
        }
        added = sync_flows([("Main", _api(withdraws=[accepted_wd]))], path=p)
        assert added == 0
        assert not p.exists()

    def test_utc_date_conversion_across_midnight(self, temp_dir: Path) -> None:
        """KST early morning → previous UTC date."""
        p = temp_dir / "flows.csv"
        api = _api(deposits=[_accepted_deposit("u-x", "1000", "2024-03-15T08:00:00+09:00")])
        sync_flows([("Main", api)], path=p)
        # 08:00 KST = 23:00 previous-day UTC → date 2024-03-14
        assert load_flows(p)[0].date == date(2024, 3, 14)

    def test_skips_non_krw(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        btc_deposit = {
            "type": "deposit",
            "uuid": "btc-1",
            "currency": "BTC",
            "state": "ACCEPTED",
            "done_at": "2024-03-15T11:24:53+09:00",
            "amount": "0.5",
            "fee": "0",
        }
        added = sync_flows([("Main", _api(deposits=[btc_deposit]))], path=p)
        assert added == 0

    def test_skips_non_accepted_state(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        rejected = {
            "type": "deposit",
            "uuid": "r-1",
            "currency": "KRW",
            "state": "REJECTED",
            "done_at": "2024-03-15T11:24:53+09:00",
            "amount": "5000000",
            "fee": "0",
        }
        added = sync_flows([("Main", _api(deposits=[rejected]))], path=p)
        assert added == 0

    def test_dedupe_on_resync(self, temp_dir: Path) -> None:
        """Re-running with the same Upbit response must not duplicate."""
        p = temp_dir / "flows.csv"
        api = _api(deposits=[_accepted_deposit("u-1", "1000", "2024-03-15T11:24:53+09:00")])
        first = sync_flows([("Main", api)], path=p)
        second = sync_flows([("Main", api)], path=p)
        assert first == 1
        assert second == 0
        assert len(load_flows(p)) == 1

    def test_api_exception_falls_through(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        api = MagicMock()
        api.get_deposit_list.side_effect = RuntimeError("Upbit down")
        api.get_withdraw_list.return_value = []
        # Should not raise — failed account just contributes 0 flows.
        added = sync_flows([("Main", api)], path=p)
        assert added == 0

    def test_multiple_accounts_aggregate(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        a1 = _api(deposits=[_accepted_deposit("u-1", "1000", "2024-03-15T11:24:53+09:00")])
        a2 = _api(deposits=[_accepted_deposit("u-2", "2000", "2024-03-16T11:24:53+09:00")])
        added = sync_flows([("acc1", a1), ("acc2", a2)], path=p)
        assert added == 2
        flows = load_flows(p)
        notes = {f.note for f in flows}
        assert any("acc1" in n for n in notes)
        assert any("acc2" in n for n in notes)
