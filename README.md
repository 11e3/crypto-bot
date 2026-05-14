# Crypto Bot

A live-trading VBO (Volatility Breakout) bot for Upbit KRW markets.
Supports multi-account, daily signal caching, position persistence, Telegram alerts, and Docker health checks.

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-slim-blue.svg)](https://hub.docker.com/)

> Korean README: [README_KR.md](README_KR.md)

## Live Trading Track Record

Real account performance based on Upbit money-weighted return.

| Year | Period | Cumulative Return | Cumulative P&L | Avg. Capital |
|---|---|---|---|---|
| 2024 | Jan 1 – Dec 31 | **+101.26%** | +17,217,701 KRW | 17,002,818 KRW |
| 2025 | Jan 1 – Dec 31 | **+19.28%** | +6,732,533 KRW | 34,915,469 KRW |
| 2026 | Jan 1 – Feb 28 | **+8.58%** | +1,250,766 KRW | 14,562,661 KRW |

<table>
<tr>
<td align="center"><b>2024</b></td>
<td align="center"><b>2025</b></td>
<td align="center"><b>2026 (Jan–Feb)</b></td>
</tr>
<tr>
<td><img src="images/2024.jpg" width="240"/></td>
<td><img src="images/2025.jpg" width="240"/></td>
<td><img src="images/2026.jpg" width="240"/></td>
</tr>
</table>

## Key Features

- Live trading on Upbit KRW pairs (`pyupbit`)
- Simultaneous multi-account execution (`ACCOUNT_1..N`)
- Daily signal recalculation at 09:00 KST (`DailySignals`)
- Per-account state file persistence
- Telegram trade/error notifications with key-based cooldown throttling
- Docker heartbeat-based health check

## Strategy Summary (VBO V1.1)

Core logic is implemented in `bot/market.py` and `bot/bot.py`.

| Parameter | Rule |
|---|---|
| Entry target | `today_open + (prev_high - prev_low) * NOISE_RATIO` |
| Entry filter | Previous day BTC close `> BTC_MA` |
| Buy trigger | Current price `>= target_price` |
| Late entry guard | Reject buy if price is more than `+LATE_ENTRY_PCT` above target |
| Exit signal | Previous day coin close `<= EMA(MA_SHORT)`; re-entry allowed same day if price breaks target again |
| Capital allocation | `equity / symbol_count`; order uses `min(alloc, cash * 0.99)` |

## Runtime Behavior

When `bot.py` starts:

1. Load `.env` (`load_env`)
2. Configure logging format (`LOG_FORMAT=text|json`)
3. Start `VBOBot().run()`

Main loop (per account, default 1-second interval):

1. Attempt recovery of unresolved pending buys
2. Fetch daily signals (recalculate if needed)
3. Liquidate positions meeting sell conditions first
4. Collect buy candidates and execute market buys

Scheduler:

- 09:00–09:01 KST: Send daily report once
- Every 30 seconds: Update `logs/.heartbeat`

## Quick Start

### 1) Local

```bash
pip install .
cp .env.example .env
python bot.py
```

### 2) Docker

```bash
docker compose up -d --build
docker compose logs -f
```

To update code only:

```bash
git pull
docker compose restart
```

## Environment Variables (`.env`)

See `.env.example` for a full example.

### Accounts (required: at least 1)

```env
ACCOUNT_1_NAME=Main
ACCOUNT_1_ACCESS_KEY=...
ACCOUNT_1_SECRET_KEY=...
```

Add additional accounts as `ACCOUNT_2_*`, `ACCOUNT_3_*`, etc.

### Strategy / Notifications / Logging

```env
SYMBOLS=BTC,ETH
MA_SHORT=5
BTC_MA=20
NOISE_RATIO=0.5

TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...

# LOG_FORMAT=json
```

### Code Constants (`bot/config.py`)

- `MIN_ORDER_KRW=5000`
- `FEE=0.0005`
- `CHECK_INTERVAL_SEC=1`
- `ORDER_DELAY_SEC=0.2`
- `LATE_ENTRY_PCT=1.0`
- `API_RETRY_COUNT=3`, `API_RETRY_DELAY=1.0`

## State Files / Log Structure

```text
logs/
├── .heartbeat
├── {account}/
│   ├── positions.json
│   ├── runtime_state.json
│   └── trades_YYYY-MM-DD.csv
```

- `positions.json`: Only positions tracked by the bot
- `runtime_state.json`: Runtime state including pending buys, buy cooldowns, and zero-balance retry counts
- `trades_*.csv`: Trade execution log

CSV fields:
`timestamp,date,action,symbol,price,quantity,amount,profit_pct,profit_krw`

## Operational Reliability

- Separate rate limits for trading API calls
  - Orders: `8 req/s`
  - Ticker: `25 req/s`
- Exponential backoff retry on API failure
- Fail-closed on signal recalculation failure (stale signals not used on new trading day)
- `SIGINT`/`SIGTERM` handling
- Buys with ambiguous fill quantity saved as pending and recovered on restart
- Sells liquidate only bot-tracked quantity, not the entire wallet balance

## Testing / Quality

```bash
pip install .[dev]
pytest
ruff check .
mypy bot
```

127 tests are collected via `pytest --collect-only -q`.

## Emergency Liquidation Script

```bash
# Simulation (default)
python scripts/liquidate.py

# Live market liquidation
python scripts/liquidate.py --execute
```

## Live Track Record on Twitter (Optional)

Automates posting daily / monthly performance updates to Twitter (X) from an
equity history CSV. Daily-changing metrics live in the tweet body; slow-changing
metrics (CAGR, Sharpe, Calmar, Max DD, Inception, Total) live on the chart —
so a new visitor grasps the whole track record from one image.

### Data sources

`data/equity_history.csv` — one row per UTC day:

```csv
date,equity
2024-01-01,17000000.00
2024-01-02,17050000.00
```

`data/flows.csv` — capital flows (deposits + / withdrawals −) so the TWR
calculation can isolate trading P&L from inflows/outflows:

```csv
date,flow_krw,note,upbit_uuid
2024-03-15,5000000.00,deposit (Main),94332e99-3a87-4a35-...
2024-06-20,-1001000.00,withdraw (Main),...
```

Both CSVs are written automatically by the bot's daily report:
- Equity snapshot via `append_snapshot()` (idempotent per UTC day).
- Flows via `sync_flows()`, which pulls Upbit `/v1/deposits` + `/v1/withdraws`
  and dedupes by Upbit's UUID. ACCEPTED KRW entries only.

By default, the snapshot sums equity across all configured accounts. To track
only a subset (e.g. publish a sub-account while keeping the main account
private), set `TWITTER_TRACK_ACCOUNTS=name1,name2` in `.env`.

### Tweet schedule

| Trigger | Workflow | Contents |
|---|---|---|
| 00:00 UTC daily | `.github/workflows/twitter-daily.yml` | `Today / MTD / YTD / DD from peak` + equity curve with stats panel |
| 00:05 UTC, day 1 | `.github/workflows/twitter-monthly.yml` | `Month / YTD` + full tear-sheet (equity, drawdown, last-12-months bars, stats) |

Quarterly / half-year / annual posts are intended to be hand-written with a
retrospective comment.

All return metrics are **time-weighted (TWR)**: capital flows are subtracted
from equity changes before computing returns. A 10M KRW deposit doesn't show
as a +100% day. The plotted curve is **cumulative return (%)** — currency-free,
so no chart/tweet ever exposes the actual account balance.

The two drawdown metrics are deliberately separated:

- **DD from peak** (daily tweet) — current NAV vs. all-time-high NAV. Dynamic,
  often 0% when at ATH.
- **Max DD** (stats panel) — worst historical peak-to-trough on NAV. Static
  once realized; withdrawal-induced equity drops do NOT count.

### Setup

```bash
pip install ".[twitter]"
```

Set GitHub Actions secrets (from a Twitter app with Read+Write):
`TWITTER_API_KEY`, `TWITTER_API_SECRET`, `TWITTER_ACCESS_TOKEN`, `TWITTER_ACCESS_SECRET`.

### Local dry-run

```bash
python scripts/post_daily_tweet.py --equity-csv data/equity_history.csv --dry-run
python scripts/post_monthly_tweet.py --equity-csv data/equity_history.csv --dry-run
```

Charts render to `data/output/` without hitting the Twitter API.

## Daily Log Backup to GitHub (Optional)

`scripts/backup_logs_to_github.sh` mirrors a whitelisted slice of the bot's
runtime artifacts — per-account `trades_<date>.csv`, `equity_history.csv`,
`flows.csv` — into a separate private repo via SSH. Daily cron commits
make the track record append-only and externally cross-verifiable by
`order_id` against Upbit's order history.

The script's header has the full one-time setup (SSH deploy key, host
alias, clone path). Default cron entry (server is KST):

```cron
# 09:30 KST = 00:30 UTC — just after the bot's daily snapshot
30 9 * * * /opt/crypto-bot/scripts/backup_logs_to_github.sh \
    >> /opt/crypto-bot/logs/github_backup.log 2>&1
```

Re-runs are no-ops when nothing changed, so over-cron is safe.

## Project Structure

```text
crypto-bot/
├── bot.py
├── bot/
│   ├── account.py
│   ├── bot.py
│   ├── config.py
│   ├── logger.py
│   ├── market.py
│   ├── tracker.py
│   ├── utils.py
│   └── performance/        # Twitter track-record automation
│       ├── equity.py       # CSV history + flows loader + writers
│       ├── flow_sync.py    # Pulls Upbit deposits/withdraws into flows.csv
│       ├── metrics.py      # TWR-based CAGR/Sharpe/Calmar/MDD on NAV series
│       ├── charts.py       # Daily chart + monthly tear-sheet (NAV-scaled)
│       ├── composer.py     # Tweet text formatting
│       └── twitter_client.py
├── scripts/
│   ├── backup_logs_to_github.sh  # Daily mirror of trade/equity CSVs to a private logs repo
│   ├── liquidate.py
│   ├── post_daily_tweet.py
│   └── post_monthly_tweet.py
├── tests/
│   ├── unit/
│   └── integration/
├── Dockerfile
├── docker-compose.yml
└── pyproject.toml
```

## Disclaimer

- Test with small amounts before live trading.
- The Upbit API key requires at minimum "View assets" and "Place orders" permissions.
- All investment decisions and resulting profits or losses are the user's sole responsibility.
