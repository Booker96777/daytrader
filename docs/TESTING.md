# Testing

## Run

```bash
pip install -r requirements.txt pytest
python -m pytest -q
```

## Current count

- `main` at `713f099` (after PR #12 and PR #13): **324 tests collected, 324 passed** (counted with `pytest --collect-only` and a full run).

| File | Tests |
| --- | --- |
| `tests/test_crypto.py` | 64 |
| `tests/test_equity_history.py` | 44 |
| `tests/test_profit_vaults.py` | 35 |
| `tests/test_session.py` | 28 |
| `tests/test_virtual_books.py` | 28 |
| `tests/test_risk.py` | 25 |
| `tests/test_pipeline.py` | 24 |
| `tests/test_llm.py` | 22 |
| `tests/test_backtest.py` | 17 |
| `tests/test_watchlist.py` | 12 |
| `tests/test_setup_pnl.py` | 9 |
| `tests/test_market.py` | 7 |
| `tests/test_stats.py` | 5 |
| `tests/test_signals.py` | 4 |

## How tests are written

- `unittest.TestCase` classes with `unittest.mock.patch`; pytest collects and runs them. No pytest fixtures are used.
- No network and no real keys: Alpaca, Anthropic and xAI calls are mocked or replaced with test doubles.
- `tests/conftest.py` points `VIRTUAL_BOOKS_FILE` at a temp directory so the suite never writes books into the repo.

## Rules

- **All tests must pass before any merge.**
- Never skip, delete or weaken a test to make a change pass. If a test is wrong, explain why and get Booker's agreement before changing it.
- Add tests for new behavior and for bug fixes.
- There is no CI configuration in the repo; run the suite locally before opening or updating a PR.
