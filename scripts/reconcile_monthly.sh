#!/usr/bin/env bash
# Monthly live-vs-backtest reconciliation, reported to Telegram.
#
# Runs scripts/reconcile_live.py on the bot host with --telegram. The host is
# the right place: it reads the live logs/ directly and the same .env the bot
# trades with (strategy params + Telegram credentials), so the backtest can't
# drift from the live config.
#
# Setup (one-time, on the server): add one crontab line. Server timezone is
# KST; 09:40 on the 1st lands after the 09:00 opening sells and the 09:30 logs
# backup, so last month's final exits are already in the CSVs:
#
#   40 9 1 * * /opt/crypto-bot/scripts/reconcile_monthly.sh \
#       >> /opt/crypto-bot/logs/reconcile.log 2>&1
#
# Dry run by hand (prints the report, sends the Telegram digest):
#   /opt/crypto-bot/scripts/reconcile_monthly.sh
#
# Exit codes: 0 ok; 1 when the 3-month gap breaches the threshold or the run
# fails (the failure is also sent to Telegram).

set -euo pipefail

SRC="${SRC:-/opt/crypto-bot}"
THRESHOLD="${THRESHOLD:-3.0}"

cd "$SRC"

# Same interpreter the bot runs under, when it lives in a venv next to the code
if [[ -n "${PYTHON:-}" ]]; then
  :
elif [[ -x venv/bin/python ]]; then
  PYTHON=venv/bin/python
elif [[ -x .venv/bin/python ]]; then
  PYTHON=.venv/bin/python
else
  PYTHON=python3
fi

echo "[reconcile] $(date -u +%FT%TZ) using $PYTHON"
exec "$PYTHON" scripts/reconcile_live.py --logs logs --threshold "$THRESHOLD" --telegram
