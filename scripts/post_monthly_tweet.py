"""Post the monthly tear-sheet tweet (intended for the 1st of each month UTC).

Reports the just-closed month: month return, YTD, last-12-month bar chart,
and the full track-record stats panel.
"""

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bot.config import load_env  # noqa: E402
from bot.performance.charts import tear_sheet  # noqa: E402
from bot.performance.composer import monthly_text  # noqa: E402
from bot.performance.equity import DEFAULT_PATH, load  # noqa: E402
from bot.performance.metrics import monthly_snapshot, track_record  # noqa: E402
from bot.performance.twitter_client import TwitterCreds, post_tweet  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Post the monthly tear-sheet tweet.")
    parser.add_argument("--equity-csv", type=Path, default=DEFAULT_PATH)
    parser.add_argument("--out-dir", type=Path, default=Path("data/output"))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render text + tear-sheet but do not call Twitter.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env()

    points = load(args.equity_csv)
    ms = monthly_snapshot(points)
    tr = track_record(points)
    text = monthly_text(ms)
    chart_path = tear_sheet(points, tr, ms, args.out_dir / f"monthly_{ms.as_of.isoformat()}.png")

    logging.info("Tweet text:\n%s", text)
    logging.info("Tear-sheet: %s", chart_path)

    if args.dry_run:
        logging.info("Dry-run: skipping post")
        return 0

    creds = TwitterCreds.from_env()
    tweet_id = post_tweet(text, chart_path, creds)
    logging.info("Posted tweet id=%s", tweet_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
