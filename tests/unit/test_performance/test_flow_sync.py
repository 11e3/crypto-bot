"""Tests for bot.performance.flow_sync."""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bot.performance.equity import load_flows
from bot.performance.flow_sync import FlowSyncError, UpbitFlowClient, sync_flows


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
            withdraws=[_done_withdraw("u-wd-1", "1000000", "2024-06-20T15:00:00+09:00", fee="1000")]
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

    def test_api_exception_is_reported_after_merging_the_rest(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        api = MagicMock()
        api.get_deposit_list.side_effect = RuntimeError("Upbit down")
        api.get_withdraw_list.return_value = [
            _done_withdraw("u-w-1", "500000", "2026-11-30T13:33:13+09:00")
        ]
        with pytest.raises(FlowSyncError) as exc:
            sync_flows([("Main", api)], path=p)
        assert exc.value.added == 1
        assert "Main deposit list" in str(exc.value)
        # The list that did answer is still on file.
        assert [f.flow for f in load_flows(p)] == [-501000.0]

    def test_none_answer_is_a_failure_not_no_flows(self, temp_dir: Path) -> None:
        """pyupbit returns None when it swallowed an API error (2026-11-30: a 403)."""
        p = temp_dir / "flows.csv"
        api = _api()
        api.get_withdraw_list.return_value = None
        with pytest.raises(FlowSyncError) as exc:
            sync_flows([("Main", api)], path=p)
        assert exc.value.added == 0
        assert "Main withdraw list" in str(exc.value)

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


def _resp(status: int, payload: object) -> MagicMock:
    r = MagicMock()
    r.status_code = status
    r.json.return_value = payload
    return r


class TestUpbitFlowClient:
    def test_query_goes_in_the_url_and_is_signed(self) -> None:
        signer = MagicMock()
        signer._request_headers.return_value = {"Authorization": "Bearer x"}
        rows = [_done_withdraw("u-w-1", "500000", "2026-11-30T13:33:13+09:00")]
        with patch("bot.performance.flow_sync.requests.get", return_value=_resp(200, rows)) as get:
            out = UpbitFlowClient(signer).get_withdraw_list("KRW")

        assert out == rows
        query = {"currency": "KRW", "limit": 100, "page": 1}
        signer._request_headers.assert_called_once_with(query)
        args, kwargs = get.call_args
        assert args[0].endswith("/v1/withdraws")
        assert kwargs["params"] == query
        assert "data" not in kwargs  # a GET body is what Upbit answers with 403
        assert kwargs["headers"] == {"Authorization": "Bearer x"}

    def test_non_200_raises(self) -> None:
        signer = MagicMock()
        with (
            patch("bot.performance.flow_sync.requests.get", return_value=_resp(403, None)),
            pytest.raises(RuntimeError, match="deposits HTTP 403"),
        ):
            UpbitFlowClient(signer).get_deposit_list("KRW")

    def test_non_list_answer_raises(self) -> None:
        signer = MagicMock()
        with (
            patch(
                "bot.performance.flow_sync.requests.get",
                return_value=_resp(200, {"error": {"name": "x"}}),
            ),
            pytest.raises(RuntimeError, match="not a list"),
        ):
            UpbitFlowClient(signer).get_withdraw_list("KRW")

    def test_reads_further_pages_until_a_short_one(self) -> None:
        signer = MagicMock()
        full = [
            _accepted_deposit(f"u-{i}", "1000", "2024-03-15T11:24:53+09:00") for i in range(100)
        ]
        last = [_accepted_deposit("u-last", "1000", "2024-03-15T11:24:53+09:00")]
        with patch(
            "bot.performance.flow_sync.requests.get",
            side_effect=[_resp(200, full), _resp(200, last)],
        ) as get:
            out = UpbitFlowClient(signer).get_deposit_list("KRW")

        assert len(out) == 101
        assert [c.kwargs["params"]["page"] for c in get.call_args_list] == [1, 2]

    def test_end_to_end_records_the_withdrawal(self, temp_dir: Path) -> None:
        p = temp_dir / "flows.csv"
        signer = MagicMock()
        rows = [_done_withdraw("u-w-1", "500000", "2026-11-30T13:33:13+09:00")]

        def fake_get(url: str, **kwargs: object) -> MagicMock:
            return _resp(200, rows if url.endswith("/withdraws") else [])

        with patch("bot.performance.flow_sync.requests.get", side_effect=fake_get):
            added = sync_flows([("sh", UpbitFlowClient(signer))], path=p)

        assert added == 1
        flows = load_flows(p)
        assert flows[0].date == date(2026, 11, 30)
        assert flows[0].flow == -501000.0
