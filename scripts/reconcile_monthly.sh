#!/usr/bin/env bash
# Monthly live-vs-backtest reconciliation, reported to Telegram.
#
# Runs scripts/reconcile_live.py on the bot host with --telegram. The host is
# the right place: it reads the live logs/ directly and the same .env the bot
# trades with (strategy params + Telegram credentials), so the backtest can't
# drift from the live config.
#
# Setup (one-time, on the server): add one line to the crontab of the user that
# owns /opt/crypto-bot. Server timezone is KST; 09:40 on the 1st lands after the
# 09:00 opening sells and the 09:30 logs backup, so last month's final exits are
# already in the CSVs:
#
#   40 9 1 * * /opt/crypto-bot/scripts/reconcile_monthly.sh \
#       >> /opt/crypto-bot/logs/reconcile.log 2>&1
#
# Run it by hand the same way to get a digest right away.
#
# Where it runs: the host python when it has pandas + pyupbit, otherwise a
# throwaway container from the bot's own image (the usual case — the bot runs
# under docker-compose and the host python has neither). That container mounts
# the code, logs and .env read-only and never touches the running bot.
# `docker run` rather than `docker-compose run`: compose v1 breaks for users
# whose ~/.local carries a newer `requests` ("http+docker" URL scheme error).
#
# Exit codes: 0 ok; 1 when the 3-month gap breaches the threshold or the run
# fails (the failure is also sent to Telegram).

set -euo pipefail

SRC="${SRC:-/opt/crypto-bot}"
THRESHOLD="${THRESHOLD:-3.0}"
IMAGE="${IMAGE:-crypto-bot_vbo-bot}" # compose v1 names it <project>_<service>

cd "$SRC"
args=(scripts/reconcile_live.py --logs logs --threshold "$THRESHOLD" --telegram)
echo "[reconcile] $(date -u +%FT%TZ)"

if [[ -n "${PYTHON:-}" ]]; then
  exec "$PYTHON" "${args[@]}"
elif python3 -c "import pandas, pyupbit" 2>/dev/null; then
  exec python3 "${args[@]}"
else
  exec docker run --rm \
    -v "$SRC/.env:/app/.env:ro" \
    -v "$SRC/bot:/app/bot:ro" \
    -v "$SRC/scripts:/app/scripts:ro" \
    -v "$SRC/logs:/app/logs:ro" \
    "$IMAGE" python "${args[@]}"
fi
