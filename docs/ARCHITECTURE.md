# Architecture

Source: `main` at `713f099` (after PR #12 and PR #13).

## Stack

- Python (pinned `3.12` in `.python-version`), Flask web server.
- `alpaca-py` (Alpaca trading, stock data, crypto data, news), `anthropic` SDK, `requests` (xAI calls), `python-dotenv`.
- Front end: one static HTML page, inline CSS, vanilla JS and SVG. No build step.
- Tests: pytest running `unittest`-style test files.
- No database. State is JSON and JSON Lines files (see [DATABASE.md](DATABASE.md)).

## Process

`python app.py` (Procfile `web: python app.py`; `railway.json` start command `python app.py`, restart on failure, max 10 retries). One process:

- Flask serves the dashboard on `0.0.0.0` and `$PORT` (else `DASHBOARD_PORT`, default 8000).
- A daemon thread runs the stock agent (`agent.Trader`).
- A second daemon thread runs the crypto engine (`crypto_agent.CryptoTrader`) with its own Alpaca clients, unless `CRYPTO_ENABLED` is off.
- On startup it exits if the Alpaca keys or the active LLM provider's key are missing.

## Modules

| File | Role |
| --- | --- |
| `app.py` | Flask routes, dashboard password gate, engine threads, `/api/state` assembly, manual flatten/resume endpoints |
| `config.py` | every setting, from environment variables / `.env`, with aggression profiles (`low`, `normal`, `high`; default `high`) |
| `agent.py` | stock AI loop, system prompt, tools (`get_account`, `get_positions`, `get_snapshot`, `get_bars`, `get_quote`, `get_news`, `place_order`, `finish_cycle`), fallback entry, end-of-day flatten, JSON Lines logger `log()` |
| `llm.py` | LLM provider switch: Anthropic SDK client or `XAIClient` that speaks the same Anthropic-shaped interface |
| `market.py` | stock intraday levels (VWAP, opening range, EMAs) and setup scoring; no broker imports |
| `risk.py` | hard stock guardrails: size, open positions, exposure, trades per day, daily loss, stop checks, PDT, short checks |
| `broker.py` | Alpaca wrapper: clock, account, positions, bars, quotes, news, orders, crypto orders and stop-limits, closes, fill activities |
| `crypto_agent.py` | 24/7 crypto loop: exits, entries, protection sync, pause/resume, flatten |
| `crypto_market.py` | crypto 15-minute long-only setups (rolling range, VWAP reclaim, momentum, EMA cross, EMA pullback), ATR stops, trend and spread filters |
| `crypto_risk.py` | crypto sizing, caps, cooldowns, daily loss halt, persisted crypto state |
| `virtual_books.py` | Stocks and Crypto virtual balances, reconciliation with Alpaca, profit vaults, one-time rebuild token |
| `equity_history.py` | per-book equity curve and trade markers for the charts (recorder only) |
| `setup_pnl.py` | closed trades tagged by setup, persisted stats |
| `stats.py` | fills to round trips, win rate, P&L stats |
| `clocks.py` | safe time comparisons |
| `backtest.py` | offline replay of historical bars through the live setups |
| `pipeline.py` | read-only dashboard view: maps event-log rows to pipeline stages and the latest decision (display only, places no orders) |
| `static/index.html` | the dashboard, including the PR #12 hero P&L, pipeline strip, signal line, ticker and badges |

## Data flow

```
Alpaca API (paper)
  -> broker.py
  -> stock agent (agent.py + llm.py + market.py + risk.py)   [market hours]
  -> crypto engine (crypto_agent.py + crypto_market.py + crypto_risk.py) [24/7]
  -> Alpaca orders / fills
  -> virtual_books.py splits fills into Stocks and Crypto books, sweeps vaults
  -> equity_history.py records curves and markers; setup_pnl.py records setup stats
  -> GET /api/state (app.py) assembles books, charts, account, stats, positions, feeds
  -> pipeline.py reads the tail of the event log and adds the `pipeline` key
  -> static/index.html polls /api/state every 10 s and renders
```

### `pipeline` in `/api/state`

PR #12 added `pipeline.py` and a `pipeline` key to `GET /api/state`. `pipeline.tail_rows()` reads only the last 800,000 bytes of `LOG_FILE`, and `pipeline.build()` returns:

- `stages`: 11 stages, each with `id`, `book`, `label`, `module`, `types`, `last_ts`, `last_type`, `age_s`, `count_1h` (events in the last 60 minutes) and a plain-language `detail`. Stocks: data + signals (`cycle_start`), AI decision (`thought`, `summary`, `tool`), risk gate (`blocked`, `declined`, `halted`), executor (`trade` open, `fallback`), exit manager (`trade` close, `flatten`), setup P&L (`setup_pnl` for stocks). Crypto: data + signals (`crypto_account`), risk gate (`crypto_blocked`, `crypto_declined`, `crypto_halt`), executor (`crypto_trade`), exit manager (`crypto_stop`, `crypto_target`, `crypto_trail`, `crypto_flatten`), setup P&L (`setup_pnl` for crypto). There is no crypto AI stage and no separate sizing stage.
- `signal`: the newest decision event (`trade`, `fallback`, `blocked`, `declined`, `halted`, `flatten`, `crypto_trade`, `crypto_blocked`, `crypto_declined`, `crypto_halt`, `crypto_stop`, `crypto_target`, `crypto_flatten`) with `ts`, `type`, `tone`, `text`, `book`, `age_s` and `score` (only if the event has one), or `null`.
- `window_minutes` (60) and `server_time`.

If building it fails, `pipeline` is `{"stages": [], "signal": null, "error": ...}` and the rest of the payload is unaffected.

Both engines write events to `LOG_FILE` (`trader_log.jsonl`) through `agent.log()`, which also prints to stdout. `/api/state` returns the last 60 feed events of known types.

Routes: `GET /`, `GET /api/state`, `POST /api/flatten`, `POST /api/flatten/crypto`, `POST /api/crypto/resume`. All are behind the password gate, which does nothing when `DASHBOARD_PASSWORD` is empty.

## Stock AI agent and LLM_PROVIDER

- Each cycle the agent checks the daily loss limit, builds context (snapshot, ranked signals, headlines, recent cycles, notes) and converses with the model for up to `MAX_TOOL_STEPS` (default 12) tool steps.
- Every `place_order` goes through `risk.RiskManager.check_order()` before `broker.py`.
- If nothing opened and the fallback rules apply (after `FALLBACK_TIME`, default 10:30), a reduced-size entry can be forced.
- `LLM_PROVIDER`: `anthropic` (default; `grok`, `x.ai` are aliases for xai). Unknown values raise an error.
  - `anthropic`: real Anthropic SDK, `CLAUDE_MODEL` (default `claude-sonnet-5-5`), `ANTHROPIC_API_KEY`, `MAX_OUTPUT_TOKENS` default 2000.
  - `xai`: `XAIClient` over `XAI_BASE_URL` (default `https://api.x.ai/v1`), `XAI_API_MODE` `responses` (default) or `chat`, `XAI_MODEL` (default `grok-4.7`), `XAI_API_KEY`, `MAX_OUTPUT_TOKENS` default 8000. Retries 408/409/429/5xx twice.
- Prompt, tools, risk checks and decision handling are the same for both providers.
- If the model API fails (for example out of credits), the cycle logs an `error` and no new stock decision is made that cycle.

## Crypto engine

Rule-based, long-only, no model calls. Each cycle (default 1 minute): roll the ET day, check the daily loss halt, snapshot the watchlist, enforce stops/targets/trails, enter on full setups that pass risk checks (up to `CRYPTO_ENTRIES_PER_CYCLE`), sync the resting stop-limit, save state. Default watchlist: BTC/USD, ETH/USD, SOL/USD, AVAX/USD, LINK/USD, DOGE/USD.

## Virtual books and vaults

On first creation each book is allocated (50/50 of Alpaca equity by default, or fixed bases via `BOOK_BASE_CAPITAL`). Cash then moves with real Alpaca fills of that asset class. Realized profit above the base is swept to that book's vault. `VIRTUAL_BOOKS_RESET_TOKEN` triggers a one-time rebuild that archives old files as `*.pre-reset-<stamp>.json`.

## Hosting (Railway)

These deployment facts come from the project's Railway setup, not from files in the repo:

- Project `artistic-stillness`, service `web`, environment `production`.
- Volume `daytrader-data` mounted at `/data`; `VIRTUAL_BOOKS_FILE` points at `/data/virtual_books.json`.
- Deploys from the GitHub repo `Booker96777/daytrader`, branch `main` (a merge to `main` deploys).
- Dashboard: https://web-production-7f8429fc.up.railway.app/

In the repo: `Procfile`, `railway.json`, `.python-version`.

## Environment variable names (names only)

Keys and mode: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`, `LIVE_TRADING`, `DASHBOARD_PASSWORD`.

LLM: `LLM_PROVIDER`, `CLAUDE_MODEL`, `XAI_MODEL`, `XAI_BASE_URL`, `XAI_API_MODE`, `MAX_OUTPUT_TOKENS`, `MAX_TOOL_STEPS`.

Stocks: `AGGRESSION`, `CYCLE_MINUTES`, `OPENING_RANGE_MINUTES`, `FALLBACK_TIME`, `WATCHLIST`, `MAX_POSITION_PCT`, `MAX_OPEN_POSITIONS`, `MAX_GROSS_EXPOSURE_PCT`, `MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`, `FLATTEN_MINUTES_BEFORE_CLOSE`.

Crypto: `CRYPTO_ENABLED`, `CRYPTO_CYCLE_MINUTES`, `CRYPTO_BAR_MINUTES`, `CRYPTO_WATCHLIST`, `CRYPTO_MAX_POSITION_PCT`, `CRYPTO_MAX_OPEN_POSITIONS`, `CRYPTO_MAX_GROSS_EXPOSURE_PCT`, `CRYPTO_MAX_TRADES_PER_DAY`, `CRYPTO_DAILY_LOSS_LIMIT_PCT`, `CRYPTO_ENTRIES_PER_CYCLE`, `CRYPTO_MIN_STOP_PCT`, `CRYPTO_MAX_STOP_PCT`, `CRYPTO_ATR_PERIOD`, `CRYPTO_ATR_MULT`, `CRYPTO_MIN_REWARD_RISK`, `CRYPTO_TARGET_R`, `CRYPTO_MIN_TARGET_PCT`, `CRYPTO_TAKER_FEE_PCT`, `CRYPTO_SPREAD_BUFFER_PCT`, `CRYPTO_MAX_SPREAD_PCT`, `CRYPTO_TRAIL_ARM_PCT`, `CRYPTO_COOLDOWN_MINUTES`, `CRYPTO_STOP_LIMIT_BAND_PCT`, `CRYPTO_MOMENTUM_BARS`, `CRYPTO_RANGE_BARS`, `CRYPTO_MIN_RVOL`, `CRYPTO_EMA_FAST`, `CRYPTO_EMA_SLOW`, `CRYPTO_EMA_SLOPE_BARS`, `CRYPTO_REQUIRE_TREND`, `CRYPTO_MIN_NOTIONAL`, `CRYPTO_CASH_BUFFER_PCT`, `CRYPTO_ACCOUNT_LOG_MINUTES`, `CRYPTO_STATE_FILE`.

Books and storage: `VIRTUAL_BOOKS_ENABLED`, `VIRTUAL_BOOKS_FILE`, `EQUITY_HISTORY_FILE`, `BOOK_BASE_CAPITAL`, `VIRTUAL_BOOKS_RESET_TOKEN`, `STOCK_STARTING_EQUITY`, `CRYPTO_STARTING_EQUITY`, `STOCK_ALLOCATION_PCT`, `CRYPTO_ALLOCATION_PCT`, `SETUP_PNL_FILE`, `LOG_FILE`.

Server: `PORT` (set by the host), `DASHBOARD_PORT`.
