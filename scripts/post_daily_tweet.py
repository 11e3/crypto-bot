"""Post the daily live-track-record tweet (intended for UTC 00:00 cron).

Reads equity history + capital flows from CSVs, computes daily-changing
TWR metrics + a fixed track-record stats panel, renders the chart, and posts.

Use `--dry-run` to render the image and print the tweet text without
hitting the Twitter API (safe for CI smoke-tests).
"""

import argparse
import logging
import sys
from pathlib import Path

# Make `bot` importable when invoked from the repo root.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_env  # noqa: E402
from bot.performance.charts import daily_chart  # noqa: E402
from bot.performance.composer import backtest_text, daily_text  # noqa: E402
from bot.performance.equity import DEFAULT_FLOWS_PATH, DEFAULT_PATH, load, load_flows  # noqa: E402
from bot.performance.metrics import daily_snapshot, track_record  # noqa: E402
from bot.performance.twitter_client import TwitterCreds, post_tweet  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Post the daily track-record tweet.")
    parser.add_argument("--equity-csv", type=Path, default=DEFAULT_PATH)
    parser.add_argument(
        "--flows-csv",
        type=Path,
        default=None,
        help=(
            "Flows CSV path. Default: data/flows.csv in live mode, "
            "none in --backtest mode (backtest series is assumed already "
            "flow-adjusted; pass an explicit path to opt in)."
        ),
    )
    parser.add_argument("--out-dir", type=Path, default=Path("data/output"))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render text + chart but do not call Twitter.",
    )
    parser.add_argument(
        "--backtest",
        action="store_true",
        help="Label output as Backtest (chart title + [BACKTEST] tweet prefix).",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env()

    if args.flows_csv is not None:
        flows_path = args.flows_csv
    elif args.backtest:
        flows_path = None
    else:
        flows_path = DEFAULT_FLOWS_PATH

    points = load(args.equity_csv)
    flows = load_flows(flows_path) if flows_path is not None else []
    snap = daily_snapshot(points, flows)
    tr = track_record(points, flows)
    if args.backtest:
        text = backtest_text(tr)
        label = "Backtest"
        chart_prefix = "backtest"
    else:
        text = daily_text(snap)
        label = "Live Track Record"
        chart_prefix = "daily"
    chart_path = daily_chart(
        points,
        tr,
        args.out_dir / f"{chart_prefix}_{snap.as_of.isoformat()}.png",
        flows,
        label=label,
    )

    logging.info("Tweet text:\n%s", text)
    logging.info("Chart: %s", chart_path)
    if flows:
        logging.info("Loaded %d flow record(s)", len(flows))

    if args.dry_run:
        logging.info("Dry-run: skipping post")
        return 0

    creds = TwitterCreds.from_env()
    tweet_id = post_tweet(text, chart_path, creds)
    logging.info("Posted tweet id=%s", tweet_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
