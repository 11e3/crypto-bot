#!/usr/bin/env bash
# Daily snapshot of trade logs into the private logs repo.
#
# Mirrors a whitelisted subset of /opt/crypto-bot — only the artifacts that
# constitute the live track record — into a local clone of the logs repo,
# then commits + pushes. No-op if nothing changed (so safe to over-cron).
#
# Setup (one-time, on the server):
#
#   1. Create the GitHub repo (private):
#        gh repo create 11e3/crypto-bot-logs --private  (or via web)
#
#   2. Generate a dedicated SSH key for this server:
#        ssh-keygen -t ed25519 -f ~/.ssh/crypto_bot_logs -N ""
#
#   3. Add the public key (~/.ssh/crypto_bot_logs.pub) as a
#      *Deploy key* on crypto-bot-logs with "Allow write access" CHECKED.
#
#   4. Add an SSH host alias so this script doesn't depend on the
#      account's default key:
#        cat >>~/.ssh/config <<EOF
#        Host github-bot-logs
#          HostName github.com
#          User git
#          IdentityFile ~/.ssh/crypto_bot_logs
#          IdentitiesOnly yes
#        EOF
#
#   5. Clone the logs repo to LOGS_REPO (see config below):
#        git clone git@github-bot-logs:11e3/crypto-bot-logs.git /opt/crypto-bot-logs
#
#   6. Schedule (server timezone is KST; 09:30 KST = 00:30 UTC, just after
#      the bot's daily snapshot writes for the day):
#        30 9 * * * /opt/crypto-bot/scripts/backup_logs_to_github.sh \
#            >> /opt/crypto-bot/logs/github_backup.log 2>&1
#
# Exit codes: 0 success or no-op; non-zero on error (cron will email).

set -euo pipefail

# --- Config -----------------------------------------------------------------

SRC="${SRC:-/opt/crypto-bot}"
LOGS_REPO="${LOGS_REPO:-/opt/crypto-bot-logs}"
BRANCH="${BRANCH:-main}"
COMMIT_NAME="${COMMIT_NAME:-crypto-bot}"
COMMIT_EMAIL="${COMMIT_EMAIL:-bot@localhost}"

# --- Preflight --------------------------------------------------------------

if [[ ! -d "$SRC" ]]; then
  echo "[backup] SRC missing: $SRC" >&2
  exit 1
fi
if [[ ! -d "$LOGS_REPO/.git" ]]; then
  echo "[backup] LOGS_REPO is not a git checkout: $LOGS_REPO" >&2
  echo "[backup] See setup steps in this script's header." >&2
  exit 1
fi

# --- Sync whitelisted artifacts --------------------------------------------

cd "$LOGS_REPO"

# Refresh from remote in case of manual commits / multiple machines.
git fetch --quiet origin "$BRANCH"
git checkout --quiet "$BRANCH"
git pull --quiet --rebase --autostash origin "$BRANCH"

mkdir -p data logs

# Per-account trade CSVs only. Exclude runtime_state.json, positions.json,
# .pid, .heartbeat, and any future internal-state files.
rsync -a --delete \
  --include='*/' \
  --include='trades_*.csv' \
  --include='trades_*.v[0-9]*.csv' \
  --exclude='*' \
  "$SRC/logs/" logs/

# Equity history + capital flows (track-record inputs).
for f in equity_history.csv flows.csv; do
  if [[ -f "$SRC/data/$f" ]]; then
    cp -f "$SRC/data/$f" "data/$f"
  fi
done

# --- Commit if changed ------------------------------------------------------

if [[ -z "$(git status --porcelain)" ]]; then
  echo "[backup] No changes ($(date -u +%FT%TZ))"
  exit 0
fi

git add -A
git -c "user.name=$COMMIT_NAME" -c "user.email=$COMMIT_EMAIL" \
  commit --quiet -m "logs: $(date -u +%Y-%m-%d)"
git push --quiet origin "$BRANCH"
echo "[backup] Pushed $(date -u +%FT%TZ)"
