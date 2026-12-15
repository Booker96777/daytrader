# PRD: Daytrader

Status: describes `main` at `713f099` (PR #12 and PR #13 merged). Written from the code, not from plans.

## What it is

Daytrader is a **paper-trading** day-trading bot with two independent books on one Alpaca paper account, plus a web dashboard:

- **Stocks**: an AI agent (`agent.py`). Each cycle during US market hours it gets a watchlist snapshot, ranked setups and headlines, and uses tools to buy, sell, short or cover. The model API is picked by `LLM_PROVIDER` (`anthropic` by default, or `xai` for Grok). Longs and shorts, day trades only; stock positions are flattened `FLATTEN_MINUTES_BEFORE_CLOSE` (default 10) minutes before the close.
- **Crypto**: a rule-based 24/7 engine (`crypto_agent.py`). Long-only, no model calls. Signals on 15-minute bars, stops/targets checked every minute, a broker-side GTC stop-limit as a backstop.
- **Virtual books** (`virtual_books.py`): the single Alpaca cash balance is split into a Stocks book and a Crypto book, so each engine is sized and halted against its own money. Each book has a **profit vault**: realized profit above the book's base (`BOOK_BASE_CAPITAL`, default 50000) is swept into the vault and never traded; unrealized gains are never swept; the vault never refills losses.
- **Dashboard** (`static/index.html`, served by `app.py`): a single page that polls `GET /api/state` every 10 seconds. It shows a hero combined P&L with trade stats and a last-12 dot grid, a pipeline strip with a signal line, a ticker tape of watched symbols, the two book cards with vaults, live per-book equity charts with trade markers, the combined Alpaca account, crypto status, stats, positions, closed trades, per-setup P&L, and the agent and crypto feeds. Buttons: CLOSE ALL, CLOSE CRYPTO, RESUME CRYPTO (each asks for confirmation).

It is hosted on Railway (see [ARCHITECTURE.md](ARCHITECTURE.md)). The dashboard is public by the owner's choice.

## Who uses it

Booker Dechert, the solo owner, who watches it from a phone or desktop. There are no other users, accounts or roles in the code.

## Core features (as built)

1. Automated stock trading by an AI agent with hard risk checks in `risk.py` that the model cannot bypass.
2. Automated 24/7 crypto trading on fixed rules with its own risk limits (`crypto_risk.py`).
3. Separate Stocks and Crypto virtual balances and profit vaults.
4. Dashboard: balances, vaults, equity charts, stats, positions, closed trades, per-setup P&L, feeds.
5. Manual controls: close all, close crypto and pause, resume crypto.
6. Backtester (`backtest.py`) that replays history through the same setups. Offline tool, places no orders.
7. Persisted state on the Railway volume so restarts and redeploys keep books, history and setup stats.

## Out of scope

- Real-money trading. `LIVE_TRADING` must equal `yes-i-understand-the-risk` to go live; it stays unset (paper) unless Booker explicitly decides otherwise.
- Changing strategies, defaults, risk limits, watchlists or filters without Booker's explicit approval.
- Multi-user access, login systems, or adding a dashboard password (Booker chose public, no password).
- Crypto shorts (Alpaca crypto is long-only).
- Anything not asked for. Do not invent features.

## What "done" means for a change

- It does what was asked and nothing more.
- It follows [AGENTS.md](AGENTS.md), [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md) for UI work, and [SECURITY.md](SECURITY.md).
- The full test suite passes (`python -m pytest -q`; 300 tests on `main`), and new behavior has tests.
- Strategies, defaults, risk limits and paper mode are unchanged unless Booker approved the change.
- It is on a branch with a pull request. It is merged only after Booker's own explicit approval.
- After deploy, the live dashboard and `/api/state` are checked: page loads, `mode` is `PAPER`, both engines report their expected status.
