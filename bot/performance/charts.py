"""Equity-curve charts with stats panels (CTA-style tear-sheets).

The plotted curve is cumulative return (NAV − 1, as percent). KRW values
never appear on any axis or annotation — the entire image is currency-free.
Operators can still read raw equity from `data/equity_history.csv` (on disk).

Two products:

* `daily_chart`: cumulative-return curve + fixed stats panel. Lives at top
  of every daily tweet so a new visitor grasps the track record in one image.
* `tear_sheet`: cumulative-return + drawdown + last-12-months bars + stats.
  Attached to the monthly tweet.

Requires the optional `[twitter]` extras (matplotlib).
"""

from collections.abc import Sequence
from pathlib import Path

import matplotlib

matplotlib.use("Agg")  # Headless backend — CI/Docker have no display.

import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402

from .equity import EquityPoint, Flow  # noqa: E402
from .metrics import MonthlySnapshot, TrackRecord, drawdown_series_twr, nav_series  # noqa: E402

_EQUITY_COLOR = "#1da1f2"
_DRAWDOWN_COLOR = "#d83a3a"
_DRAWDOWN_EDGE = "#a02828"
_POSITIVE = "#2ca64f"
_NEGATIVE = "#d83a3a"

_PANEL_FMT = (
    "CAGR       {cagr}\n"
    "Sharpe     {sharpe}\n"
    "Calmar     {calmar}\n"
    "Max DD     {mdd}\n"
    "Total      {total}\n"
    "Inception  {inception}"
)


def _fmt_pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _fmt_ratio(x: float) -> str:
    return f"{x:.2f}"


def _stats_text(tr: TrackRecord) -> str:
    return _PANEL_FMT.format(
        cagr=_fmt_pct(tr.cagr),
        sharpe=_fmt_ratio(tr.sharpe),
        calmar=_fmt_ratio(tr.calmar),
        mdd=_fmt_pct(tr.max_dd),
        total=_fmt_pct(tr.total_return),
        inception=tr.inception.isoformat(),
    )


def _format_date_axis(ax: plt.Axes) -> None:
    ax.xaxis.set_major_locator(mdates.AutoDateLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))


def _cumulative_return_pct(points: Sequence[EquityPoint], flows: Sequence[Flow]) -> list[float]:
    """Cumulative return (NAV − 1) in percent. Currency-free; never exposes KRW."""
    return [(n - 1.0) * 100 for n in nav_series(points, flows)]


def daily_chart(
    points: Sequence[EquityPoint],
    tr: TrackRecord,
    out: Path,
    flows: Sequence[Flow] = (),
    label: str = "Live Track Record",
) -> Path:
    """Render the daily cumulative-return chart with stats panel."""
    if len(points) < 2:
        raise ValueError("daily_chart needs at least 2 equity points")

    dates = [p.date for p in points]
    curve = _cumulative_return_pct(points, flows)
    ymin = min(0.0, min(curve))

    fig, ax = plt.subplots(figsize=(12.8, 7.2), dpi=125)
    ax.plot(dates, curve, color=_EQUITY_COLOR, linewidth=1.8)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax.fill_between(dates, curve, ymin, alpha=0.08, color=_EQUITY_COLOR)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax.axhline(0, color="black", linewidth=0.5, alpha=0.4)
    ax.set_title(
        f"{label}   {tr.inception.isoformat()} → {tr.as_of.isoformat()}",
        fontsize=14,
        loc="left",
        pad=12,
    )
    ax.set_ylabel("Cumulative return (%)")
    ax.grid(True, alpha=0.25)
    _format_date_axis(ax)
    fig.autofmt_xdate()

    ax.text(
        0.012,
        0.978,
        _stats_text(tr),
        transform=ax.transAxes,
        ha="left",
        va="top",
        fontsize=10,
        family="monospace",
        bbox={
            "boxstyle": "round,pad=0.6",
            "facecolor": "white",
            "edgecolor": "#cccccc",
            "alpha": 0.92,
        },
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(out, dpi=125, bbox_inches="tight")
    plt.close(fig)
    return out


def tear_sheet(
    points: Sequence[EquityPoint],
    tr: TrackRecord,
    ms: MonthlySnapshot,
    out: Path,
    flows: Sequence[Flow] = (),
    label: str = "Live Track Record",
) -> Path:
    """Render the monthly tear-sheet: equity + drawdown + 12m bars + stats."""
    if len(points) < 2:
        raise ValueError("tear_sheet needs at least 2 equity points")

    fig = plt.figure(figsize=(12.8, 12.0), dpi=125)
    gs = fig.add_gridspec(3, 2, height_ratios=[3.0, 1.4, 1.8], hspace=0.55, wspace=0.25)
    ax_eq = fig.add_subplot(gs[0, :])
    ax_dd = fig.add_subplot(gs[1, :])
    ax_bar = fig.add_subplot(gs[2, 0])
    ax_panel = fig.add_subplot(gs[2, 1])

    dates = [p.date for p in points]
    curve = _cumulative_return_pct(points, flows)
    ymin = min(0.0, min(curve))
    ax_eq.plot(dates, curve, color=_EQUITY_COLOR, linewidth=1.8)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax_eq.fill_between(dates, curve, ymin, alpha=0.08, color=_EQUITY_COLOR)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax_eq.axhline(0, color="black", linewidth=0.5, alpha=0.4)
    ax_eq.set_title(
        f"{label}   {tr.inception.isoformat()} → {tr.as_of.isoformat()}",
        fontsize=14,
        loc="left",
    )
    ax_eq.set_ylabel("Cumulative return (%)")
    ax_eq.grid(True, alpha=0.25)
    _format_date_axis(ax_eq)

    dd_pct = [d * 100 for d in drawdown_series_twr(points, flows)]
    ax_dd.fill_between(dates, dd_pct, 0, color=_DRAWDOWN_COLOR, alpha=0.45)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax_dd.plot(dates, dd_pct, color=_DRAWDOWN_EDGE, linewidth=1.0)  # type: ignore[arg-type]  # stubs reject date sequences; matplotlib converts them
    ax_dd.axhline(0, color="black", linewidth=0.6)
    ax_dd.set_ylabel("Drawdown (%)")
    ax_dd.grid(True, alpha=0.25)
    _format_date_axis(ax_dd)
    fig.autofmt_xdate()

    if ms.last_12m_returns:
        labels = [k[2:4] + "/" + k[5:7] for k, _ in ms.last_12m_returns]  # YY/MM
        values = [v * 100 for _, v in ms.last_12m_returns]
        colors = [_POSITIVE if v >= 0 else _NEGATIVE for v in values]
        ax_bar.bar(labels, values, color=colors)
        ax_bar.axhline(0, color="black", linewidth=0.6)
        ax_bar.set_title("Last 12 months", loc="left", fontsize=11)
        ax_bar.set_ylabel("Return (%)")
        ax_bar.tick_params(axis="x", labelsize=8, rotation=30)
        ax_bar.grid(True, alpha=0.2, axis="y")
    else:
        ax_bar.text(
            0.5,
            0.5,
            "Insufficient history\nfor 12-month bars",
            ha="center",
            va="center",
            transform=ax_bar.transAxes,
            fontsize=10,
            color="#666666",
        )
        ax_bar.set_axis_off()

    ax_panel.axis("off")
    ax_panel.text(
        0.02,
        0.98,
        _stats_text(tr),
        transform=ax_panel.transAxes,
        ha="left",
        va="top",
        fontsize=11,
        family="monospace",
        bbox={
            "boxstyle": "round,pad=0.8",
            "facecolor": "white",
            "edgecolor": "#cccccc",
        },
    )

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=125, bbox_inches="tight")
    plt.close(fig)
    return out
