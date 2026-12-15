# Data and storage

**There is no database.** The app keeps its state in JSON and JSON Lines files on disk, and reads everything else live from Alpaca on each request or cycle.

## Files

| File (default name) | Path setting | Written by | Contents |
| --- | --- | --- | --- |
| `virtual_books.json` | `VIRTUAL_BOOKS_FILE` | `virtual_books.py` | Stocks and Crypto books: starting equity, cash, cost basis, day anchors, vault balances, vault sweep rows, applied reset token, reset history |
| `virtual_books_history.json` | `EQUITY_HISTORY_FILE`, else next to the books file | `equity_history.py` | per-book equity curve points, trade markers (one per fill), per-symbol cost basis for marker P&L |
| `setup_pnl.json` | `SETUP_PNL_FILE` | `setup_pnl.py` | open lots tagged by setup and closed trades with setup, asset class, prices, qty, P&L, fee estimate, R, exit reason |
| `crypto_state.json` | `CRYPTO_STATE_FILE` | `crypto_risk.py` | crypto day, trades today, realized today, basis, halt reason, paused flag, stop/target plans, equity anchor, cooldowns |
| `trader_log.jsonl` | `LOG_FILE` | `agent.log()` | append-only event log (one JSON object per line); the source of the dashboard feeds |
| `*.pre-reset-<UTC stamp>.json` | beside the originals | reset logic | archives of the books, equity history and setup P&L files made by a one-time rebuild |

Writes to the JSON files are atomic: write `<file>.tmp`, then `os.replace`. The log is appended under a thread lock.

## Persistence on Railway

The container filesystem is replaced on each deploy, so files must live on the volume mounted at `/data`. `VIRTUAL_BOOKS_FILE` is set to `/data/virtual_books.json`, and the history file follows it into `/data`. `SETUP_PNL_FILE` is set on Railway, but this document does not confirm its value. `CRYPTO_STATE_FILE` and `LOG_FILE` default to the working directory; whether they point at `/data` is not set in the repo. Without the volume, a redeploy starts fresh books from current equity.

## Rules

- Never delete, truncate or hand-edit these files or their `pre-reset` archives. They hold book, vault and trade history.
- Tests must not write into the repo: `tests/conftest.py` points `VIRTUAL_BOOKS_FILE` at a temp directory, and tests use temp paths for the other files.
- `.gitignore` excludes `.env`, `trader_log.jsonl`, `crypto_state.json`, `setup_pnl.json`, `virtual_books.json`, `virtual_books_history.json`.
