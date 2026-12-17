# Crypto Bot

Upbit KRW 마켓 실매매용 VBO(Volatility Breakout) 봇입니다.
멀티 계좌, 일일 시그널 캐시, 포지션 영속화, Telegram 알림, 단일 인스턴스 가드,
Docker 헬스체크, Twitter 트랙레코드 자동화 파이프라인을 포함합니다.

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/Docker-slim-blue.svg)](https://hub.docker.com/)

> English README: [README.md](README.md)

## 실거래 수익률 트랙레코드

Upbit 금액가중수익률 기준 실계좌 성과입니다.

| 연도 | 기간 | 누적 수익률 | 누적 손익 | 평균 투자금 |
|---|---|---|---|---|
| 2024 | 01.01 ~ 12.31 | **+101.26%** | +17,217,701 KRW | 17,002,818 KRW |
| 2025 | 01.01 ~ 12.31 | **+19.28%** | +6,732,533 KRW | 34,915,469 KRW |
| 2026 | 01.01 ~ 12.16 | **−13.12%** | −2,317,810 KRW | 17,658,716 KRW |

2024년과 2025년 대부분은 이전 전략의 성과입니다(2024년은 리플(XRP) 중심). 현재 전략은 2025년 12월쯤부터 운용했습니다.

<table>
<tr>
<td align="center"><b>2024년</b></td>
<td align="center"><b>2025년</b></td>
<td align="center"><b>2026년 (12월 16일까지)</b></td>
</tr>
<tr>
<td><img src="images/2024.jpg" width="240"/></td>
<td><img src="images/2025.jpg" width="240"/></td>
<td><img src="images/2026.jpg" width="240"/></td>
</tr>
</table>

## 핵심 기능

- Upbit KRW 페어 실매매 ([`pyupbit`](https://github.com/sharebook-kr/pyupbit))
- 멀티 계좌 동시 실행 (`ACCOUNT_1..N`)
- 09:00 KST 기준 일일 시그널 재계산 (`DailySignals`, 실패 시 fail-closed)
- 계좌별 상태 파일 영속화: 포지션, pending buy, 쿨다운/재시도 카운터
- Telegram 체결/오류 알림 (키 기반 쿨다운 스로틀)
- PID 파일 기반 단일 인스턴스 가드 (호스트별로 스코프, stale 자동 정리)
- Docker heartbeat 헬스체크
- 감사 가능한 풍부한 trade CSV (order_id, 전략 버전, 시그널 컨텍스트, 수수료, 체결 후 상태)
- 선택: Twitter 라이브 트랙레코드 자동화 (데일리 + 월간 tear-sheet)
- 선택: 일일 로그를 private GitHub 로그 레포로 미러링

## 전략 요약 (VBO v1.1)

전략 핵심은 [bot/market.py](bot/market.py)와 [bot/bot.py](bot/bot.py)에 있습니다.

| 항목 | 규칙 |
|---|---|
| Entry target | `today_open + (prev_high - prev_low) * NOISE_RATIO` |
| Entry filter | 전일 BTC 종가 `> SMA(BTC_MA)` (BTC 강세장 필터) |
| Buy trigger | 현재가 `>= target_price` |
| Late entry 보호 | 현재가가 목표가보다 `+LATE_ENTRY_PCT`% **초과**해서 위에 있을 때만 매수 거부 (목표가 아래에서 돌파 시는 정상 체결) |
| Exit signal | 전일 코인 종가 `<= EMA(MA_SHORT)` → 다음 09:00 KST 개장 시점에 청산 |
| Opening sell 타이밍 | 종목별 시그널이 처음 도착할 때 **하루에 한 번** 처리. 매도가 실패하면 30초마다 재시도. 같은 세션 안에서 신규 진입한 포지션은 당일 청산하지 않음 |
| Re-entry | 아침 매도 후 시그널이 여전히 buy이고 가격이 다시 target을 돌파하면 같은 날 재진입 허용 |
| 자금 배분 | `equity / len(SYMBOLS)`; 주문당 `min(alloc, cash * 0.99)`; 매수 사이마다 cash 재조회 |

`equity` 계산은 `cash + Σ tracked_qty * current_price`이므로, 봇이 체결하지
않은 수동 매수분은 cash에 포함될 뿐 코인 평가액에는 이중 카운트되지 않습니다.

## 런타임 동작

`bot.py` 실행 흐름:

1. `.env` 로드 ([`load_env`](bot/config.py))
2. 로깅 포맷 설정 (`LOG_FORMAT=text|json`)
3. `logs/.pid`로 단일 인스턴스 락 획득 (포맷: `hostname:pid`).
   같은 호스트에 라이브 인스턴스가 또 떠 있으면 즉시 종료 + Telegram 알림.
   다른 호스트의 PID 파일이나 죽은 프로세스의 PID 파일은 자동으로 덮어씀.
4. 시작 시점에 데일리 리포트 1회 전송 (운영자가 즉시 상태 파악)
5. `VBOBot().run()` 시작

계좌별 메인 루프 (기본 1초 간격):

1. 미해결 pending buy 복구 시도 (체결 ACK 누락 케이스 회복)
2. 당일 시그널 조회 / 필요 시 재계산 (날짜 롤오버 시 stale fail-closed)
3. **Opening sell** — 세션당 1회, 시그널이 처음 도착하는 09:00 KST 시점
4. 매수 후보 수집 후 시장가 매수 (사이즈 분배 적용)

백그라운드:

- **Heartbeat**: 30초마다 `logs/.heartbeat` 갱신 (Docker healthcheck용).
  계좌 루프가 5분 넘게 멈추면 갱신을 중단하고 Telegram으로 알림
- **데일리 리포트 스케줄러**: 거래일당 1회, 09:00 KST 이후 Telegram 리포트
  전송 (거래일 기준이라 틱이 밀려도 누락되지 않음) + Twitter 파이프라인용
  equity 스냅샷 + Upbit 자금흐름 동기화 트리거. 시그널이 아직 없으면
  `SIGNAL_WAIT_SEC`까지 기다린 뒤 전송

종료: `SIGINT` / `SIGTERM` → `running=False` → 루프 정리 → PID 파일 삭제 →
"Bot Stopped" Telegram 전송.

## Quick Start

### 1) 로컬 실행

```bash
pip install .
cp .env.example .env  # 키 채우기
python bot.py
```

### 2) Docker 실행

```bash
docker compose up -d --build
docker compose logs -f
```

코드만 갱신:

```bash
git pull
docker compose restart
```

### 3) push 시 자동 배포

[.github/workflows/deploy.yml](.github/workflows/deploy.yml)이 `main` CI 통과
후 봇 호스트에 SSH로 접속해 `git pull` + `systemctl restart bot`을 실행하고,
`logs/.heartbeat`가 새로 갱신되는지 확인합니다. 안 올라오면 이전 커밋으로
자동 롤백합니다. 서버 사전 설정과 필요한 repo Secret 4개는 해당 파일 상단에
정리해 두었습니다.

compose 파일은 `./logs`, `./data`, `./bot`, `./bot.py`를 마운트합니다. 로그와
데이터는 컨테이너 재빌드 후에도 보존되고, 코드 마운트는 read-only입니다.

## 환경 변수 (`.env`)

전체 예시: [.env.example](.env.example).

### 계좌 (필수: 최소 1개)

```env
ACCOUNT_1_NAME=Main
ACCOUNT_1_ACCESS_KEY=...
ACCOUNT_1_SECRET_KEY=...
```

`ACCOUNT_2_*`, `ACCOUNT_3_*` … 형태로 추가합니다. 3개 연속 빈 슬롯이 나오면
탐색을 멈추고, 자격 정보가 일부만 있는 계좌는 경고 후 스킵합니다.

### 전략 / 알림 / 로깅

```env
SYMBOLS=BTC,ETH      # 쉼표 구분, 공백 없이
MA_SHORT=3           # exit signal용 EMA 기간
BTC_MA=30            # BTC 강세장 entry filter용 SMA 기간
NOISE_RATIO=0.5      # 0 < ratio <= 1 (0.1–0.9 벗어나면 경고)

TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...

# LOG_FORMAT=json    # 기본값: text
```

### Twitter 파이프라인 (선택)

```env
TWITTER_API_KEY=...
TWITTER_API_SECRET=...
TWITTER_ACCESS_TOKEN=...
TWITTER_ACCESS_SECRET=...

# 트윗에 노출할 계좌 부분집합. 미설정 시 전체 계좌 합산.
# TWITTER_TRACK_ACCOUNTS=sub
```

### 코드 상수 ([bot/config.py](bot/config.py))

| 상수 | 값 |
|---|---|
| `MIN_ORDER_KRW` | 5000 |
| `FEE` | 0.0005 |
| `CHECK_INTERVAL_SEC` | 1 |
| `ORDER_DELAY_SEC` | 0.2 |
| `LATE_ENTRY_PCT` | 1.0 |
| `API_RETRY_COUNT` | 3 |
| `API_RETRY_DELAY` | 1.0 |
| 주문 rate limit | 8 req/s (Upbit 한도: 10) |
| 시세 rate limit | 25 req/s (Upbit 한도: 30) |

계좌 안전 상수 ([bot/account.py](bot/account.py)):

| 상수 | 값 | 용도 |
|---|---|---|
| `ZERO_BALANCE_RETRY_LIMIT` | 3 | 잔고 0이 연속 N회면 추적 포지션 제거 |
| `BUY_RETRY_COOLDOWN_SEC` | 300 | 매수 실패/모호 체결 시 심볼별 쿨다운 |
| `PENDING_BUY_TIMEOUT_SEC` | 1800 | pending buy 30분 내 해소 안 되면 포기 |
| `DUST_THRESHOLD_KRW` | 1000 | 거래소 라운딩 잔재로 보고 포지션 정리 |

## 상태 파일 / 로그 구조

```text
logs/
├── .heartbeat                       # epoch 초, 30초마다 갱신
├── .pid                             # "hostname:pid" 단일 인스턴스 락
├── {account}/
│   ├── positions.json               # 봇이 추적하는 포지션만
│   ├── runtime_state.json           # pending_buys, buy_block_until, zero_balance_counts
│   ├── trades_YYYY-MM-DD.csv        # UTC 날짜별 1파일
│   └── trades_YYYY-MM-DD.v1.csv     # 헤더 스키마 변경 시 회전 보관
data/
├── equity_history.csv               # 일일 총자산 스냅샷
└── flows.csv                        # KRW 입출금 (Upbit에서 자동 동기화)
```

### Trade CSV 스키마

체결 1건당 1행. 각 행은 `order_id`로 Upbit 주문 내역과 독립 검증 가능한
감사 등급 스키마입니다:

```
timestamp, date, order_id, strategy_name, strategy_version,
symbol, side, order_type, price, qty, amount, fee, fee_currency,
signal_data, account_balance_krw, position_after,
profit_pct, profit_krw,
reference_price, slippage_pct, slippage_krw, is_live, notes
```

- `strategy_version`: 프로세스 시작 시점 short git SHA (레포 밖에서 실행되면
  `"unknown"`, 예를 들어 빌드된 이미지 내부).
- `signal_data`, `position_after`: JSON 문자열.
- `profit_pct` / `profit_krw`: BUY 행에서는 비어 있음.
- `reference_price`: 주문 직전 조회가. `slippage_pct` / `slippage_krw`는
  **불리한** 체결일 때 양수 (매수는 호가보다 비싸게, 매도는 싸게 체결).
  거래소가 준 실제 체결 평균가이고 조회가도 성공한 경우에만 기록되며,
  잔고 차이로 역산한 가격은 취득원가로는 쓰되 측정값으로 남기지 않습니다.
- `notes`: 특수 케이스 구분 — `"pending-buy recovered"`,
  `"manual liquidation"`(`liquidate.py`에서 기록), 자유 코멘트 등.
- 시작 시점에 파일이 있는데 헤더가 구식이면 `trades_<date>.vN.csv`로 회전
  (기존 데이터 보존)하고 새 파일로 다시 시작합니다.

## 운영 안정성 포인트

- **단일 인스턴스 가드**: PID 파일이 호스트별로 스코프됨. 죽은 컨테이너의
  잔존 PID는 자동 교체. 같은 호스트나 같은 컨테이너의 두 번째 프로세스는
  막지만, 호스트명이 다른 **두 번째 컨테이너는 막지 못하므로** 같은 계좌로
  컨테이너를 두 개 띄우지 마세요.
- **부분 시그널**: 한 종목의 캔들 조회가 실패하면 나머지는 매매하고, 빠진
  종목은 30초마다 재시도.
- **주문 응답 유실**: 매수 응답이 없으면 잔고 변화로 체결 여부를 먼저 확인.
  타임아웃 때문에 두 번 사는 일을 방지.
- **rate limit 분리**: 주문 vs. 시세 엔드포인트 별도 제한.
- **API 실패 시 exponential backoff retry**.
- **시그널 fail-closed**: 09:00 KST 거래일 롤오버에서 재계산 실패하면 stale
  시그널로 매매하지 않고 30초마다 재시도. 재계산은 직렬화되어, 진행 중일 때
  들어온 스레드는 빈 결과를 받지 않고 대기 후 같은 결과를 공유합니다. 단
  대기에는 상한(`RECALC_WAIT_SEC`)이 있습니다 — pyupbit이 timeout 없이
  요청하므로 한 요청이 멈추면 모든 계좌 루프가 묶일 수 있기 때문입니다.
- **캔들 신선도 검증**: 09:00:00 정각에는 Upbit에 새 일봉이 아직 없을 수 있고,
  그러면 전일 `open`이 그날 목표가로 캐시되어 하루 종일 잘못된 기준으로
  매매합니다. 마지막 캔들이 당일 거래일자가 될 때까지 재계산하고,
  `STALE_CANDLE_GRACE_SEC`를 넘기면 영구 정지 대신 그대로 진행합니다.
- **슬리피지 추적**: 모든 체결을 주문 직전 조회가와 비교해 측정 →
  Trade CSV 기록, 데일리 리포트에 `SLIPPAGE_WINDOW_DAYS` 집계,
  `Account.SLIPPAGE_ALERT_PCT` 초과 시 Telegram 경고.
- **Pending buy 복구**: 매수는 체결됐는데 거래소가 제때 fill 응답을 안 주면
  pending 저장. 다음 틱에 `get_order` + 잔고 변화량으로 재조합하여 포지션
  반영. `PENDING_BUY_TIMEOUT_SEC` 초과(또는 종결 상태인데 0 체결)면 정리 +
  알림.
- **이중 매도 방지**: 매도는 제출됐지만 fill 응답이 모호한 경우, 추적
  포지션은 제거합니다 (재제출 위험 < 미체결 잔재 보유 위험).
- **Dust 가드**: `DUST_THRESHOLD_KRW` 미만 잔재는 주문 없이 포지션 정리.
- **매도 수량 = 지갑 전체 잔고**: 봇 외부에서 수동 매수한 코인도 같이
  청산됩니다. 분리하고 싶다면 별도 계좌를 쓰세요.
- **Graceful shutdown**: `SIGINT` / `SIGTERM` 처리.
- **Telegram 에러 스로틀**: 같은 키의 에러는 300초 쿨다운으로 합쳐서 전송.
- **알림 배칭**: `batch_notifications()` 블록 안의 모든 전송을 Telegram 1건으로
  합칩니다 — 매매 1패스당 1건(몇 종목이 체결되든), 시작 시 1건(배너 + 리포트).
  ContextVar 기반이라 `asyncio.to_thread` 워커까지 전파되면서 계좌별 배치는
  분리되고, 4096자를 넘을 때만 분할합니다.

## 테스트 / 품질

```bash
pip install -e ".[dev]"
pytest
ruff check . && ruff format --check .
mypy bot --ignore-missing-imports
```

CI는 `main`/`develop` push와 `main`에 대한 PR마다 lint, mypy, 테스트
매트릭스(Python 3.10/3.11/3.12), Docker 빌드, Bandit 보안 스캔을 실행합니다.
[.github/workflows/ci.yml](.github/workflows/ci.yml) 참고.

## 긴급 청산 스크립트

```bash
python scripts/liquidate.py            # 시뮬레이션(기본)
python scripts/liquidate.py --execute  # 실제 시장가 청산
```

실제 실행 시에는 `notes="manual liquidation"` 행이 표준 trade CSV에 기록되어,
일일 백업과 Twitter 파이프라인이 자동 매도와 동일 스키마로 인식합니다.
가치 `< 5000 KRW` 더스트는 스킵합니다.

## 라이브 vs 백테스트 대조 (월 1회)

```bash
python scripts/reconcile_live.py                                  # 봇 호스트에서
python scripts/reconcile_live.py --logs ../crypto-bot-logs/logs --account sh --since 2026-05-14
```

`.env` 파라미터로 라이브 규칙을 Upbit 일봉에 재현한 뒤, 모든 라이브 매매를
같은 (종목, 진입일)의 백테스트 매매와 짝지어 분류합니다: `matched`(차이는
체결 비용), `MISSED`(라이브가 시그널을 놓침), `EXTRA`(시그널 없이 매매). 월별
차이를 대략적인 포트폴리오 %p로 분해해 출력하고, 최근 3개월 누적 차이가
`--threshold`(기본 ±3%p)를 넘으면 exit 1로 종료합니다. 라이브가 백테스트를
따라가고 있다면 부진은 체결이 아니라 레짐 때문입니다.

매월 Telegram으로 받으려면 봇 호스트 crontab에 한 줄 추가하세요
([`scripts/reconcile_monthly.sh`](scripts/reconcile_monthly.sh) 헤더 참고):

```cron
40 9 1 * * /opt/crypto-bot/scripts/reconcile_monthly.sh >> /opt/crypto-bot/logs/reconcile.log 2>&1
```

## Twitter 트랙레코드 자동화 (선택)

CSV 기반 equity 히스토리에서 일일 / 월간 성과 트윗을 자동 게시합니다.
일별 변동치는 트윗 본문에, 천천히 바뀌는 집계 지표(CAGR, Sharpe, Calmar,
Max DD, Inception, Total)는 차트 안에 박아 — 새로 유입된 사람이 이미지
한 장으로 트랙레코드 전체를 파악할 수 있도록 설계했습니다.

### 데이터 소스

`data/equity_history.csv` — UTC 날짜별 1행:

```csv
date,equity
2024-01-01,17000000.00
2024-01-02,17050000.00
```

`data/flows.csv` — 자금흐름 (입금 + / 출금 −). TWR이 매매 P&L과 자금
입출금을 분리하기 위해 사용:

```csv
date,flow_krw,note,upbit_uuid
2024-03-15,5000000.00,deposit (Main),94332e99-3a87-4a35-...
2024-06-20,-1001000.00,withdraw (Main),...
```

두 CSV는 봇 데일리 리포트가 자동 작성합니다:

- equity: `append_snapshot()` — UTC 같은 날에 대해 idempotent.
- flows: `sync_flows()` — Upbit `/v1/deposits` + `/v1/withdraws` 폴링,
  Upbit UUID로 dedupe, 완료된 KRW 항목만 (입금 `ACCEPTED`, 출금 `DONE`). 부호 규칙: 입금
  `flow_krw = +(amount − fee)`, 출금 `flow_krw = −(amount + fee)`.

기본은 설정된 모든 계좌 equity 합계를 스냅샷합니다. `.env`에
`TWITTER_TRACK_ACCOUNTS=name1,name2`를 지정하면 일부 계좌만 공개할 수 있어
서브 계정을 공개 트랙레코드로 쓰고 Main은 비공개로 둘 수 있습니다.

예시 시드는 `data/equity_history.example.csv`, `data/flows.example.csv`로
체크인되어 있습니다.

### 트윗 스케줄

| 트리거 | 워크플로 | 내용 |
|---|---|---|
| 매일 00:00 UTC | [twitter-daily.yml](.github/workflows/twitter-daily.yml) | `Today / MTD / YTD / DD from peak` + 누적수익률 차트 + 통계 패널 |
| 매월 1일 00:05 UTC | [twitter-monthly.yml](.github/workflows/twitter-monthly.yml) | `Month / YTD` + 풀 tear-sheet (누적수익률, drawdown, 최근 12개월 막대, 통계) |

분기 / 반기 / 연간 포스트는 회고 코멘트를 직접 다는 수동 방식 전제입니다.

모든 수익률 지표는 **시간가중수익률(TWR)** 기반입니다 — 자금흐름은 equity
변화에서 차감 후 수익률을 계산해서 1000만원 입금이 +100% 일봉으로 잡히지
않습니다. 차트 곡선은 **누적수익률(%)** — 화폐 단위를 노출하지 않아 어떤
차트/트윗에서도 실 잔고 금액이 드러나지 않습니다.

두 가지 drawdown 지표는 의도적으로 분리되어 있습니다:

- **DD from peak** (데일리 트윗 본문) — 현재 NAV vs. 사상최고 NAV.
  동적이며 ATH일 때는 0%.
- **Max DD** (통계 패널) — NAV 시리즈의 역대 최악 peak-to-trough. 한 번
  확정되면 정적이며, 출금으로 인한 equity 하락은 포함하지 않음.

### 셋업

```bash
pip install -e ".[twitter]"
```

GitHub Actions 시크릿 (Read+Write 권한 Twitter 앱):
`TWITTER_API_KEY`, `TWITTER_API_SECRET`, `TWITTER_ACCESS_TOKEN`, `TWITTER_ACCESS_SECRET`.

### 로컬 드라이런

```bash
python scripts/post_daily_tweet.py   --equity-csv data/equity_history.csv --dry-run
python scripts/post_monthly_tweet.py --equity-csv data/equity_history.csv --dry-run

# 백테스트 시리즈 렌더링 (오늘 변동 대신 헤드라인 집계 표시, 차트 라벨
# "Backtest"로, flows.csv 자동 로드 비활성화):
python scripts/post_daily_tweet.py --equity-csv bt.csv --backtest --dry-run
```

차트는 Twitter API를 호출하지 않고 `data/output/`에 저장됩니다.

## 일일 로그 GitHub 백업 (선택)

[`scripts/backup_logs_to_github.sh`](scripts/backup_logs_to_github.sh)는 런타임
산출물 중 화이트리스트(계좌별 `trades_<date>.csv`, `equity_history.csv`,
`flows.csv`)만 SSH로 별도 private 레포에 미러링합니다. 매일 cron 커밋이
쌓이면 트랙레코드가 append-only가 되고, `order_id`로 Upbit 주문 내역과
교차 검증 가능해집니다.

스크립트 헤더에 일회성 셋업(SSH 배포키, 호스트 alias, clone 경로)이 모두
문서화되어 있습니다. 기본 cron 엔트리 (서버 타임존 KST):

```cron
# 09:30 KST = 00:30 UTC — 봇의 일일 스냅샷 직후
30 9 * * * /opt/crypto-bot/scripts/backup_logs_to_github.sh \
    >> /opt/crypto-bot/logs/github_backup.log 2>&1
```

변경이 없으면 no-op이므로 cron 빈도가 좀 더 자주여도 안전합니다.

## 프로젝트 구조

```text
crypto-bot/
├── bot.py                          # 엔트리포인트
├── bot/
│   ├── __init__.py
│   ├── account.py                  # Upbit 계좌: 매수/매도/복구/상태
│   ├── bot.py                      # 멀티 계좌 루프, 스케줄러, PID 가드
│   ├── config.py                   # env 로더, Config, rate limiter, JSON 로거
│   ├── logger.py                   # 풍부한 Trade dataclass + 회전 가능 CSV writer
│   ├── upbit_http.py               # 업비트가 거부하는 pyupbit 방식 대신 쓰는 서명 GET
│   ├── market.py                   # 가격 조회 + DailySignals (VBO 계산)
│   ├── slippage.py                 # 체결가 vs 조회가 측정 + CSV 집계
│   ├── tracker.py                  # PositionTracker — 봇 관리 포지션만
│   ├── utils.py                    # Telegram 전송/배칭 + 키 기반 에러 스로틀
│   └── performance/                # Twitter 트랙레코드 파이프라인
│       ├── equity.py               # CSV 히스토리 + flows 로더/writer (atomic)
│       ├── flow_sync.py            # Upbit 입출금 → flows.csv
│       ├── metrics.py              # NAV/TWR: CAGR, Sharpe, Calmar, MDD, MTD/YTD
│       ├── charts.py               # 데일리 차트 + 월간 tear-sheet
│       ├── composer.py             # 트윗 텍스트 포매팅
│       └── twitter_client.py
├── scripts/
│   ├── liquidate.py                # 긴급 청산 (기본 dry-run)
│   ├── reconcile_live.py           # 월간 라이브 vs 백테스트 매매 대조
│   ├── reconcile_monthly.sh        # cron 래퍼: 대조 + Telegram 요약
│   ├── post_daily_tweet.py
│   ├── post_monthly_tweet.py
│   └── backup_logs_to_github.sh    # private 로그 레포로 매일 미러링
├── tests/
│   ├── conftest.py
│   ├── unit/                       # bot/* + performance/* 단위 테스트
│   └── integration/                # end-to-end bot flow
├── data/
│   ├── equity_history.example.csv
│   └── flows.example.csv
├── .github/workflows/              # CI + twitter-daily + twitter-monthly
├── Dockerfile                      # 멀티 스테이지, python:3.12-slim
├── docker-compose.yml              # logs + data 볼륨, bot/* RO 마운트
└── pyproject.toml                  # ruff + mypy + pytest 설정
```

## 주의사항

- 실거래 전 소액으로 충분히 검증하세요.
- Upbit API 키는 최소 "자산 조회", "주문하기" 권한만 필요합니다. "출금" 권한은
  사용하지도 요구하지도 않습니다.
- 모든 투자 판단과 손익 책임은 사용자에게 있습니다.
