# Ground rules for AI agents

These apply to every AI change in this repo.

1. **Read [PRD.md](PRD.md) first**, then the doc for your area: [DESIGN_SYSTEM.md](DESIGN_SYSTEM.md), [ARCHITECTURE.md](ARCHITECTURE.md), [DATABASE.md](DATABASE.md), [SECURITY.md](SECURITY.md), [CODE_STYLE.md](CODE_STYLE.md), [TESTING.md](TESTING.md).
2. Follow the design system for any UI change. Keep the existing theme.
3. **Ask before adding packages** or dependencies.
4. **Never edit `.env`** and never commit secrets. Keys live only in environment variables.
5. **Never guess keys** or other values. If something is unknown, say so.
6. **Keep commits small** and focused, with clear messages.
7. **Never invent features.** Build only what was asked.
8. **Never delete data**, including files on `/data`, the virtual books, vault history, equity history, setup P&L, crypto state, logs and `pre-reset` archives.
9. **Never skip, delete or weaken tests.** The full suite must pass before any merge.
10. **Never change strategy, defaults, risk limits, watchlists, filters, or `LIVE_TRADING` / paper settings without Booker's explicit approval.** Real money is never touched.
11. **Merges and live switches need Booker's own explicit words.** A relayed or assumed approval is not enough.
12. The dashboard is public with no password by Booker's choice. Do not add access control unless he asks.

## Workflow

1. Branch from current `main`.
2. Make the change and add or update tests.
3. Run `python -m pytest -q`; all tests must pass.
4. Push the branch and open a pull request against `main` describing what changed, the test count, and anything left open.
5. Wait for Booker's explicit approval before merging. A merge to `main` deploys to Railway.
6. After deploy, check the live dashboard and `/api/state`.
