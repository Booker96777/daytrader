# Security

## Secrets

- API keys and the dashboard password are read **only** from environment variables (or a local `.env`, loaded by `python-dotenv` in `config.py`): `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY`, `DASHBOARD_PASSWORD`.
- Never put a key in code, tests, docs, commits, pull requests, logs or chat. Never guess or invent a key.
- `.env` is gitignored. `.env.example` holds names and empty values only.
- Startup error messages name the missing variable, never its value. Keep it that way; do not log request headers or keys.
- If a secret is ever committed, tell Booker; do not try to hide it with a rewrite.

## Dashboard access

- The dashboard is **public with no password, by Booker's choice** (Dec 12, 2026). `DASHBOARD_PASSWORD` is empty, so the HTTP Basic gate in `app.py` is inactive.
- Because the page is public, the CLOSE ALL, CLOSE CRYPTO and RESUME CRYPTO endpoints are reachable by anyone with the link. Do not add new write endpoints.
- Do not add a password or other access control unless Booker asks.

## `/api/state`

- `GET /api/state` returns trading data only: mode, engine status, watchlist, limits, clock, account, positions, stats, equity history, crypto view, exposure, books, setup P&L and feed events.
- It must never include API keys, secrets or the dashboard password. Any new field must be checked for this.

## Paper trading and real money

- Paper is the default. Live trading happens only if `LIVE_TRADING` is exactly `yes-i-understand-the-risk` (`config.LIVE`), which sets the Alpaca client to `paper=False`.
- Never change the `LIVE_TRADING` gating, the paper/live mode, or the Alpaca keys' account without Booker's own explicit approval.
- Real money is never touched. The backtester does not read `LIVE_TRADING` and places no orders.

## Strategy and risk

Strategies, defaults, risk limits and filter settings are not changed without Booker's explicit approval. See [AGENTS.md](AGENTS.md).
