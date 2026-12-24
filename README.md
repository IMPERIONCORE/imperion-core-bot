# imperion-core-bot

Live signal bot for the **CORE-X-2.5** TradingView indicator. It receives the indicator's JSON alerts and
runs deterministic checks, then a Claude review. It tracks every approved plan with the indicator's
zero-cost P1 R accounting and stores everything in PostgreSQL. It runs on Railway.

```
TradingView alert ──► POST /webhook/tradingview?token=…  ──► signals (idempotent)
                                                             │  background worker
                                                             ▼
                            deterministic checks ──► Claude gate ──► plan + executor (dry run / cTrader stub)
Live feeds (Binance / Hyperliquid poll, /webhook/bar push) ──► feed_bars ──► P1 plan tracker ──► /stats
```

## Safety defaults

| Variable | Default | Effect |
|---|---|---|
| `DRY_RUN` | `true` | Orders are built and logged, never sent |
| `CTRADER_EXECUTION_ENABLED` | `false` | Must be `true` **and** `DRY_RUN=false` to use the cTrader executor |
| `KILL_SWITCH` | `false` | `true` rejects every new signal |
| `KILL_SWITCH_SYMBOLS` | empty | Comma list of TradingView symbols to reject |
| `MAX_DAILY_LOSS_R` | `3.0` | Stop approving after −3R closed today (UTC) |
| `MAX_OPEN_PLANS` | `3` | Plus at most one open plan per symbol |
| `CLAUDE_GATE_FAIL_MODE` | `reject` | API error, timeout, refusal or schema failure means the signal is rejected |

The cTrader executor is a **stub**. It checks the credentials and builds the order request, records it as
`stub_not_sent`, and never connects to cTrader.

## Run locally

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env          # then set WEBHOOK_TOKEN and DATABASE_URL
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
uvicorn app.main:app --port 8080
```

Tests: `pytest -q`. The integration tests need `TEST_DATABASE_URL=postgresql://…` pointing at an empty
database. They drop and recreate the tables.

## Deploy on Railway

1. Push this repository to GitHub as `imperion-core-bot`.
2. In Railway, click **New Project → Deploy from GitHub repo → imperion-core-bot**. Railway reads
   `railway.json`, builds the Dockerfile and health-checks `/healthz`.
3. In the same project, click **+ New → Database → PostgreSQL**. The service is named `Postgres`.
4. Open the bot service, then **Settings → Region**. Choose **EU West (Amsterdam)** or **Southeast Asia
   (Singapore)**. Binance's API returns HTTP 451 from US addresses. If you have to stay in a US region,
   set `CRYPTO_PROVIDER=hyperliquid`.
5. Open the bot service, then **Variables**, and add:
   - `DATABASE_URL` = `${{Postgres.DATABASE_URL}}`
   - `WEBHOOK_TOKEN` = the output of `openssl rand -hex 32`
   - `ANTHROPIC_API_KEY` = a key from https://platform.claude.com (Settings → API keys)
   - `DRY_RUN` = `true`

   Every other variable is optional; `.env.example` lists them with their defaults.
6. Open the bot service, then **Settings → Networking → Generate Domain**. Your webhook is
   `https://<generated-domain>/webhook/tradingview?token=<WEBHOOK_TOKEN>`.
7. Check the deployment: `curl https://<generated-domain>/healthz` should return `{"ok":true,"dry_run":true,…}`.

Keep one replica: `numReplicas` is 1 in `railway.json`. The signal queue and the plan tracker live in
the process.

## TradingView setup

**Signals.** On the chart, keep CORE-X-2.5's **Alarm mesaj biçimi = JSON** (the default). Create an alert with
condition `IMPERION CORE X` → **Any alert() function call**. Paste the webhook URL above and leave the
message empty, because the script builds the message itself.

**CFD / FX / metals bars** (XAUUSD, US100, EURUSD, GBPUSD, USDJPY). These markets have no public tape,
so the bot gets their bars from TradingView. Add `tradingview/bar_relay.pine` to each of these charts on
the timeframe you trade. Create an alert: **Any alert() function call**, webhook
`https://<generated-domain>/webhook/bar?token=<WEBHOOK_TOKEN>`. Without these bars, signals on those
symbols are rejected as `stale_feed`. That is deliberate.

**Crypto** (`BTCUSDT.P`, `ETHUSDT.P`) is polled from Binance USDⓈ-M futures on 15m/1h/4h/12h:
klines, taker-buy delta, open interest and funding. Add more with `CRYPTO_FEEDS`, for example
`SOLUSDT.P=perp:SOLUSDT,BTCUSDT=spot:BTCUSDT`.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/webhook/tradingview` | `?token=` | CORE-X-2.5 signal. 202 when queued, 200 `duplicate` on redelivery |
| POST | `/webhook/bar` | `?token=` | Pushed closed bar `{sym,tf,t,o,h,l,c,v}` |
| GET | `/stats` | `?token=` | P1 stats: trades, wins, losses, ΣR, win %, average R, open plans |
| GET | `/feeds` | `?token=` | Last bar, age and staleness per symbol/timeframe |
| GET | `/healthz` | none | Database ping plus the safety flags |

## GitHub CI

`.github/workflows/ci.yml` runs `ruff check .` and `pytest` against a `postgres:16` service, then builds
the Docker image. It needs no secrets.
