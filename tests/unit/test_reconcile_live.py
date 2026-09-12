"""Tests for scripts/reconcile_live.py."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from bot.market import DailySignals

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "reconcile_live.py"
FEE = 0.0005


@pytest.fixture(scope="module")
def rl() -> ModuleType:
    spec = importlib.util.spec_from_file_location("reconcile_live", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["reconcile_live"] = module
    spec.loader.exec_module(module)
    return module


def _day(s: str) -> pd.Timestamp:
    return pd.Timestamp(s)


class TestTradingDay:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2026-08-20T08:32:54+00:00", "2026-08-20"),  # 17:32 KST
            ("2026-07-10T03:07:39+09:00", "2026-07-09"),  # before 09:00 KST
            ("2026-01-17T16:00:06", "2026-01-17"),  # oldest schema: naive KST
            ("2026-01-18T08:59:00", "2026-01-17"),
        ],
    )
    def test_maps_to_kst_trading_day(self, rl: ModuleType, raw: str, expected: str) -> None:
        assert rl.trading_day(pd.Timestamp(raw)) == _day(expected)


class TestSignalParity:
    """The backtest must compute the same signals the live bot does."""

    @staticmethod
    def _walk(seed: int, n: int = 40) -> pd.DataFrame:
        rng = np.random.default_rng(seed)
        end = pd.Timestamp(DailySignals._trading_date()) + pd.Timedelta(hours=9)
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.03, n)))
        open_ = np.r_[close[0], close[:-1]]
        spread = np.abs(rng.normal(0, 0.02, n)) * close
        return pd.DataFrame(
            {
                "open": open_,
                "high": np.maximum(open_, close) + spread,
                "low": np.minimum(open_, close) - spread,
                "close": close,
                "volume": 1.0,
            },
            index=pd.date_range(end=end, periods=n, freq="D"),
        )

    @pytest.mark.parametrize("seed", range(8))
    def test_matches_daily_signals(self, rl: ModuleType, seed: int) -> None:
        frames = {"KRW-BTC": self._walk(seed), "KRW-ETH": self._walk(seed + 100)}
        cfg = MagicMock(symbols=("BTC", "ETH"), ma_short=3, btc_ma=10, noise_ratio=0.5)
        with (
            patch("bot.market.get_config", return_value=cfg),
            patch("bot.market.pyupbit") as upbit,
        ):
            upbit.get_ohlcv.side_effect = lambda ticker, **_: frames[ticker]
            live = DailySignals()._calculate()
        assert live is not None

        p = rl.Params(("BTC", "ETH"), 3, 10, 0.5, FEE)
        btc = frames["KRW-BTC"]
        for symbol in p.symbols:
            sig = rl.build_signals(frames[f"KRW-{symbol}"], btc, p).iloc[-1]
            assert sig["target"] == pytest.approx(live[symbol].target_price)
            assert bool(sig["can_buy"]) == live[symbol].can_buy
            assert bool(sig["should_sell"]) == live[symbol].should_sell


class TestBacktest:
    @staticmethod
    def _sig(rows: list[tuple[float, float, float, bool, bool]]) -> pd.DataFrame:
        return pd.DataFrame(
            rows,
            columns=["open", "high", "target", "can_buy", "should_sell"],
            index=pd.date_range("2026-07-01", periods=len(rows), freq="D"),
        ).assign(valid=True)

    def test_opening_sell_then_same_day_reentry(self, rl: ModuleType) -> None:
        sig = self._sig(
            [
                (95, 101, 100, True, False),  # breakout -> enter at target 100
                (104, 108, 106, True, False),  # hold
                (110, 113, 112, True, True),  # sell at open 110, re-enter at 112
            ]
        )
        t = rl.backtest(sig, "BTC", FEE)

        assert len(t) == 2
        first, second = t.iloc[0], t.iloc[1]
        assert first["entry_px"] == 100
        assert first["exit_day"] == _day("2026-07-03")
        assert first["exit_px"] == 110
        assert first["net"] == pytest.approx((1.1 * (1 - FEE) ** 2 - 1) * 100)
        assert second["entry_day"] == _day("2026-07-03")
        assert second["entry_px"] == 112
        assert pd.isna(second["exit_day"])  # still open at the end

    def test_no_entry_when_gate_closed_or_no_breakout(self, rl: ModuleType) -> None:
        sig = self._sig(
            [
                (95, 101, 100, False, False),  # breakout but BTC filter closed
                (95, 99, 100, True, False),  # gate open but no breakout
            ]
        )
        assert rl.backtest(sig, "BTC", FEE).empty


class TestLiveTrades:
    OLD = "timestamp,date,action,symbol,price,quantity,amount,profit_pct,profit_krw\n"
    NEW = "timestamp,date,side,symbol,price,qty,amount,fee,slippage_krw\n"

    def test_reads_every_schema_and_pairs_round_trips(self, rl: ModuleType, temp_dir: Path) -> None:
        acct = temp_dir / "sh"
        acct.mkdir()
        (acct / "trades_2026-01-17.csv").write_text(
            self.OLD + "2026-01-17T16:00:06,2026-01-17,BUY,ETH,4000.0,1.0,4000.0,,\n"
        )
        (acct / "trades_2026-07-01.csv").write_text(
            self.NEW
            + "2026-07-01T05:00:00+00:00,2026-07-01,BUY,KRW-BTC,100.0,1.0,100.0,0.05,0.2\n"
            # Sells the whole wallet, 0.5 of which was bought by hand
            + "2026-07-03T00:00:10+00:00,2026-07-03,SELL,KRW-BTC,110.0,1.5,165.0,0.0825,0.1\n"
        )

        t = rl.round_trips(rl.load_fills(temp_dir, "sh"), FEE).set_index("symbol")

        btc = t.loc["BTC"]
        assert btc["entry_day"] == _day("2026-07-01")
        assert btc["exit_day"] == _day("2026-07-03")
        assert btc["net"] == pytest.approx((110 * (1 - FEE) / (100 * (1 + FEE)) - 1) * 100)
        assert btc["gross_krw"] == pytest.approx(10.0)  # bot's 1.0 coin only
        assert btc["slip_krw"] == pytest.approx(0.3)

        eth = t.loc["ETH"]  # oldest schema, still open
        assert eth["entry_day"] == _day("2026-01-17")
        assert pd.isna(eth["exit_day"])


class TestMatch:
    @staticmethod
    def _trades(rows: list[tuple[str, str, str | None, float]]) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "symbol": s,
                    "entry_day": _day(e),
                    "exit_day": _day(x) if x else pd.NaT,
                    "entry_px": 100.0,
                    "exit_px": 100 + net if x else np.nan,
                    "net": net if x else np.nan,
                }
                for s, e, x, net in rows
            ]
        )

    def test_classifies_and_attributes_the_gap(self, rl: ModuleType) -> None:
        bt = self._trades(
            [
                ("BTC", "2026-07-01", "2026-07-03", 4.0),
                ("ETH", "2026-07-02", "2026-07-05", -2.0),  # live missed it
                ("ETH", "2026-07-20", None, 0.0),  # backtest still open
            ]
        )
        live = self._trades(
            [
                ("BTC", "2026-07-01", "2026-07-03", 3.0),  # 1%p execution drag
                ("BTC", "2026-07-10", "2026-07-12", -1.0),  # no signal behind it
                ("ETH", "2026-07-20", "2026-07-22", 5.0),
            ]
        )

        m = rl.match(bt, live).set_index(["symbol", "entry_day"])

        assert m.loc[("BTC", _day("2026-07-01")), "status"] == "matched"
        assert m.loc[("ETH", _day("2026-07-02")), "status"] == "MISSED"
        assert m.loc[("BTC", _day("2026-07-10")), "status"] == "EXTRA"
        assert m.loc[("ETH", _day("2026-07-20")), "open"]

        g = rl.monthly_gap(m.reset_index(), n_symbols=2).loc[pd.Period("2026-07", "M")]
        assert g["execution"] == pytest.approx(-0.5)
        assert g["missed"] == pytest.approx(1.0)
        assert g["extra"] == pytest.approx(-0.5)
        assert g["gap"] == pytest.approx(g["execution"] + g["missed"] + g["extra"])


class TestTelegramDigest:
    P = ("BTC", "ETH"), 3, 30, 0.5, FEE

    @staticmethod
    def _live(trades: pd.DataFrame) -> pd.DataFrame:
        return trades.assign(gross_krw=0.0, fee_krw=10.0, slip_krw=0.0)

    def test_within_threshold(self, rl: ModuleType) -> None:
        bt = TestMatch._trades([("BTC", "2026-07-01", "2026-07-03", 4.0)])
        live = self._live(TestMatch._trades([("BTC", "2026-07-01", "2026-07-03", 3.8)]))
        s = rl.summarize("sh", bt, live, rl.Params(*self.P), threshold=3.0)

        msg = rl.telegram_message([s], rl.Params(*self.P), _day("2026-05-14"))

        assert not s.breach
        assert "<b>sh</b> ✅" in msg
        assert "1 matched · 0 missed · 0 extra" in msg
        assert "missed (3m)" not in msg

    def test_breach_lists_the_trades_behind_it(self, rl: ModuleType) -> None:
        bt = TestMatch._trades([("ETH", "2026-08-19", "2026-08-29", 24.0)])
        live = self._live(TestMatch._trades([("ETH", "2026-08-21", "2026-08-29", 2.5)]))
        s = rl.summarize("<sh>", bt, live, rl.Params(*self.P), threshold=3.0)

        msg = rl.telegram_message([s], rl.Params(*self.P), _day("2026-05-14"))

        assert s.breach  # (2.5 - 24) / 2 symbols = -10.75%p
        assert "<b>&lt;sh&gt;</b> ⚠️" in msg  # account names are escaped for HTML mode
        assert "missed (3m): ETH 08-19" in msg
        assert "extra (3m): ETH 08-21" in msg
        assert "check fills, downtime, bugs" in msg
