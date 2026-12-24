# Agentic Daytrader

Claude trades a paper stock account on its own. On the default (aggressive) setting it wakes
every minute during market hours, scores the whole watchlist in one batched pull, and is told
to take the trade. It can buy, sell, short, or cover. A public dashboard (no password, by the owner's choice; `DASHBOARD_PASSWORD` is left empty) shows
your paper balance, trade stats and the agent's thinking, and you can open it from your phone.

Planning docs and AI ground rules: [docs/AGENTS.md](docs/AGENTS.md).

## Files

```
app.py          start here: equity agent, 24/7 crypto engine, and the dashboard
agent.py        equity loop: wakes Claude during US market hours
backtest.py     replay historical bars through the live setups and print expectancy
crypto_agent.py crypto loop: long-only, runs nights and weekends, no model calls
crypto_market.py  15-minute long-only setups, ATR stops, and the trend filter
crypto_risk.py  crypto size, cooldown, and the equity-based daily loss halt
risk.py         hard limits every equity order must pass
broker.py       Alpaca market data, account, equity orders, and crypto orders
market.py       equity VWAP, opening range, and the per-symbol snapshot
clocks.py       time comparisons that never mix a clock time with a string
setup_pnl.py    closed trades by setup, persisted across restarts
virtual_books.py  separate Stocks and Crypto paper balances on one Alpaca account
equity_history.py persisted per-book equity curve and trade markers for the live charts
stats.py        turns filled orders into long and short round trips, win rate, P&L
static/         the dashboard page
config.py       every setting, read from environment variables / .env
```

## 1. Get your keys (tonight, ~5 min)

- **Alpaca** (free): sign up at alpaca.markets, switch to **Paper Trading**, open
  **API Keys**, click Generate. Copy the key and secret.
- **Anthropic**: console.anthropic.com → API Keys → Create key. Add a few dollars of credit.

## 2. Put it on a server so it runs while you're at work (~10 min)

Your laptop doesn't need to stay on. Railway runs it in the cloud for about $5/month
(new accounts get a one-time trial credit).

**Easiest way, from a computer:**
```bash
npm install -g @railway/cli
cd daytrader
railway login
railway init          # create a new project, any name
railway up            # uploads and starts it
```
**Or with GitHub:** put this folder in a new GitHub repo, then on railway.com choose
New Project → Deploy from GitHub repo.

Then in the Railway project, open the service → **Variables** and add:

| Variable | Value |
|---|---|
| `ALPACA_API_KEY` | your Alpaca paper key |
| `ALPACA_SECRET_KEY` | your Alpaca paper secret |
| `ANTHROPIC_API_KEY` | your Anthropic key |
| `LLM_PROVIDER` | optional. `anthropic` (default) or `xai` to run the stock agent on Grok |
| `XAI_API_KEY` | your xAI key, only needed when `LLM_PROVIDER=xai` (`XAI_MODEL` defaults to `grok-4.7`) |
| `DASHBOARD_PASSWORD` | any password you'll remember |

Finally **Settings → Networking → Generate Domain**. That URL is your dashboard.
Open it on your phone; the browser asks for a login (type anything as the username,
your `DASHBOARD_PASSWORD` as the password). Bookmark it or add it to your home screen.

The equity agent waits while the stock market is closed and starts at 9:30 ET on its own.
Crypto, if enabled (the default), trades through the close, overnight, and on weekends.

## Run it on your own computer instead

```bash
pip install -r requirements.txt
cp .env.example .env      # fill in your keys
python app.py             # open http://localhost:8000
```
It only trades while the computer is awake and the terminal is open.

## The dashboard

- **Paper balance**: equity, today's P&L, last 30 days, cash, buying power
- **Equity chart**: today (5-min) or 30 days; tap the line to read values
- **Stats** for today and 30 days: trades, win rate, realized P&L, avg win/loss,
  best/worst, profit factor, average hold time
- **Open positions** (long and short) and **closed trades** (longs and covers)
- **Agent feed**: every thought, trade, blocked order and plan
- **CLOSE ALL**: kill switch that flattens stocks and crypto, and pauses new crypto entries
- **CLOSE CRYPTO** / **RESUME CRYPTO**: flatten or resume the crypto book only
- **Crypto 24/7**: status, cycle, day P&L, exposure versus stocks, open crypto positions with stop and target, and a crypto activity feed

Balance and trade stats come straight from Alpaca, so they're the real record of the
account. The agent feed resets if the server restarts.

## What it trades

Each cycle scores every name from one 1-minute bars request and one quotes request.
Shortability is looked up once and cached. The default list (aggression `high` or `normal`) is:

`SPY, QQQ, IWM, AAPL, NVDA, MSFT, TSLA, AMD, META, AMZN, GOOGL, NFLX, COIN, PLTR, SMCI, MARA, SOXL, TQQQ, ARM, AVGO`

`AGGRESSION=low` goes back to `SPY, QQQ, IWM, AAPL, NVDA, MSFT, TSLA, AMD` and the old tight limits.
Set `WATCHLIST` to override either list. The model sees a short snapshot plus the top ranked
signals, not a candle dump, and may still pull bars for a name it is about to trade.

Longs and shorts use the same setups. A near-miss is a real signal at half size, not a skip.
A short is a sell while flat (or already short); a cover is a buy against an open short.
The agent will not flip a long into a short in one order.

The model is told that a flat day is a loss and that the default is to take the top signal.
If it opens nothing, it has to say why, and that reason is logged as `declined`. On `high`
and `normal`, if nothing has been opened by 10:30 ET and the book is flat, the code itself
takes the best signal that passes risk, at half size. On `high`, after an exit it keeps
doing that whenever the book is flat again, until the daily trade cap.

Setups, in either direction. The opening range is the first 5 minutes on `high` (15 on
`normal`, 30 on `low`), set with `OPENING_RANGE_MINUTES`. R is the distance from entry to stop.

- **Opening-range breakout / breakdown.** Through the range high or low. A tag of the level is a near signal. Stop just back through the level. Target 1.5R.
- **Continuation.** A break, a tag back to the level, and the last bar resuming. Stop back through the level.
- **Failed-breakout reversal.** A poke that comes back inside. Stop beyond the poke.
- **VWAP reclaim / rejection.** A cross of VWAP, or a near tag moving the right way. Stop through VWAP.
- **Mean reversion.** An extension away from VWAP (about 1 average bar on `high`, 2 on `low`). Target VWAP.
- **Momentum.** Break of the prior N 1-minute bars' high or low (N is 5 on `high`, 15 on `low`). Stop just beyond that level.
- **EMA 9/20 cross.** Cross with price on that side of VWAP. An EMA9 pressing into EMA20 is a near signal. Stop beyond EMA20.
- **Pullback to EMA9.** Dip into EMA9 while the fast average is still on the trend side of EMA20 and VWAP.
- **Gap-and-go / gap-fade.** In the open, a gap that holds is go; a gap that loses the open is fade back toward the prior close.

VWAP is (high + low + close) / 3, weighted by volume, on Alpaca's IEX feed, so it can sit
a little off a full-market VWAP.

## Aggression

`AGGRESSION` is `low`, `normal`, or `high` (default `high`). An explicit limit variable
overrides the profile.

| | low | normal | high (default) |
|---|---|---|---|
| Per name | 10% | 15% | 25% |
| Positions | 4 | 6 | 8 |
| Gross exposure | 40% | 80% | 150% |
| New opens / day | 20 | 25 | 30 |
| Daily loss halt | 2% | 3% | 5% |
| Cycle | 5 min | 2 min | 1 min |
| Opening range | 30 min | 15 min | 5 min |
| Near-miss signals | off | on, half size | on, half size |
| 10:30 fallback | off | one reduced entry if still flat | same, and re-enter whenever flat again |

Those rows are the stock book. Crypto does not inherit them. `MAX_POSITION_PCT`, `MAX_OPEN_POSITIONS`, `MAX_GROSS_EXPOSURE_PCT`, `MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`, and `CYCLE_MINUTES` do not change the crypto engine. Crypto has its own defaults, below, and only `CRYPTO_*` variables override them. A full stock book still does not block a crypto entry: the position slots are separate.

## Crypto, 24/7

`CRYPTO_ENABLED` defaults to on. Set it to `false` (or `0` / `off`) to run stocks only. `CRYPTO_CYCLE_MINUTES` defaults to 1 so open stops and targets are checked every minute. It does not follow `AGGRESSION` or `CYCLE_MINUTES`. Signals are not scored on those 1-minute wakes. They use `CRYPTO_BAR_MINUTES` (default 15).

The crypto engine is a second thread in the same process. It does not wait for the US cash session, it does not flatten at 15:50 ET, and it does not call Claude. The equity loop can be inside a model turn and crypto still places and manages orders. The dashboard stays on the main thread. **CLOSE CRYPTO** and **RESUME CRYPTO** still flatten or resume only the crypto book.

Default watchlist (`CRYPTO_WATCHLIST` overrides it). Alpaca's trading API and crypto data API both use the slash form. `BTCUSD` in the env var is normalized to `BTC/USD`.

`BTC/USD, ETH/USD, SOL/USD, AVAX/USD, LINK/USD, DOGE/USD`

Long only, and only a **full** setup. A near-miss is not a trade. A flat book is not a reason to buy. Mean reversion under VWAP is not a trade. Every entry also has to pass the trend filter: last price above the slow EMA, the fast EMA above the slow EMA, the slow EMA rising over `CRYPTO_EMA_SLOPE_BARS` (default 3), and price at or above the ET-day VWAP. VWAP still resets at midnight ET.

- **Rolling-range breakout.** Break of the prior N higher-timeframe bars' high (`CRYPTO_RANGE_BARS`, default 20).
- **Momentum.** Break of the prior N bars' high (`CRYPTO_MOMENTUM_BARS`, default 8).
- **VWAP reclaim.** Cross back above the ET-day VWAP, and only when the trend filter already agrees.
- **EMA cross and EMA pullback.** Fast EMA crossing above the slow EMA, or a pullback to the fast EMA, with price on the VWAP side of an uptrend.
- No shorts, no opening-range clock, and no flat-book fallback.

Stops are sized off ATR (`CRYPTO_ATR_PERIOD` 14, `CRYPTO_ATR_MULT` 1.5) and then clamped. The floor is `CRYPTO_MIN_STOP_PCT` (1.5%) and the cap is `CRYPTO_MAX_STOP_PCT` (3%). A level further away than the cap is skipped, because a stop inside that level does not honor the setup. The target is `CRYPTO_TARGET_R` (2.5R), and it is never under `CRYPTO_MIN_REWARD_RISK` (2R) or `CRYPTO_MIN_TARGET_PCT` (2.5%). It also has to clear round-trip taker fees plus a spread buffer: `CRYPTO_TAKER_FEE_PCT` is 0.25 per side, `CRYPTO_SPREAD_BUFFER_PCT` is 0.10, so the cost hurdle is about 0.60% before the 2.5% target floor. A quote wider than `CRYPTO_MAX_SPREAD_PCT` (0.20) is skipped.

The trail does not move until the peak is `CRYPTO_TRAIL_ARM_PCT` (1.25%) above the entry, which is past the round trip. After that it trails one initial risk behind the peak. It does not snap to breakeven, it never loosens, and it never crosses the bid. After any exit the symbol is on cooldown for `CRYPTO_COOLDOWN_MINUTES` (30). A stopped-out coin is not bought again on the next cycle.

Sizing is crypto's own book, not the stock profile: 12% of equity per pair (`CRYPTO_MAX_POSITION_PCT`), 3 concurrent positions (`CRYPTO_MAX_OPEN_POSITIONS`), 40% gross (`CRYPTO_MAX_GROSS_EXPOSURE_PCT`), 1 new name per cycle (`CRYPTO_ENTRIES_PER_CYCLE`), and 12 new opens per ET day (`CRYPTO_MAX_TRADES_PER_DAY`). `0` or `none` on the trade cap still means unlimited. The daily loss halt is 3% (`CRYPTO_DAILY_LOSS_LIMIT_PCT`). Stocks keep their own slots, their own gross cap, and their own `MAX_TRADES_PER_DAY`.

A crypto buy spends USD cash, not margin buying power. Before the order is sent, size is cut to cash still available after earlier buys in the same cycle, minus a small slippage buffer (`CRYPTO_CASH_BUFFER_PCT`, default 0.5%). If the remainder is under the minimum notional or quantity, the buy is skipped instead of being rejected by Alpaca. Quantities are fractional and floored to the asset's trade increment, so a value such as `2200.414820568` is submitted as that exact decimal rather than a binary float Alpaca will not accept. Orders below Alpaca's minimum qty or the $1 minimum notional (`CRYPTO_MIN_NOTIONAL`) are skipped.

Every few minutes (`CRYPTO_ACCOUNT_LOG_MINUTES`, default 5), and when cash changes, the loop logs `crypto_account`. `crypto_day_pnl` is the halt figure: the worse of mark-to-market and the fee-inclusive equity change. The same line also carries `crypto_mark_pnl`, `crypto_equity_pnl`, `equity_anchor`, `account_equity_change`, and `stock_day_pnl`, plus unrealized P&L for each book. That is the paper P&L record in the runtime logs.

The halt uses that same number. It is the worse of (1) crypto mark-to-market since midnight ET, including the taker fee on each close, and (2) the change in account equity since the day's anchor, minus the stock book's own P&L. Fees and slippage that never showed up in position marks still stop the book. It is not Alpaca's equity-session day P&L. Hitting it flattens crypto only and pauses new crypto entries until the next ET date. A stock daily-loss halt still flattens stocks only. The anchor, the stock baseline, and cooldowns reload from `crypto_state.json` after a restart. A new ET day clears the anchor and the halt. Cooldowns keep their clock.

### Alpaca crypto constraints

Checked against the alpaca-py enums shipped with this app:

- Crypto order types are market, limit, and stop_limit. There is no stop-market and no trailing-stop order.
- Crypto order class is simple only. Bracket, OTO, and OCO are equity-only, so a crypto entry cannot carry an equity-style bracket stop.
- A resting limit at the target would lock quantity that the stop needs, and there is no OCO to cancel one when the other fills. Entries and exits stay IOC market orders so a stop or a target actually gets out. The GTC sell stop-limit is only the backstop for the gap between cycles. Its limit sits `CRYPTO_STOP_LIMIT_BAND_PCT` (0.5%) under the stop so a fast print can still fill. Maker fees are not worth a missed exit.
- The engine also checks the stop, the target, and the software trail every cycle. Replacing the resting stop-limit cancels the old order first (it holds quantity). Between that cancel and the new ack, the software stop is the protection.
- Closing a crypto position cancels open orders on that pair first, then closes. If Alpaca answers `held_for_orders` / insufficient qty, it cancels again and retries. The symbol in the URL is encoded (`BTC%2FUSD`); a raw slash is a different path and the close never arrives.
- Crypto is long-only. A sell with no long is rejected in code before it is sent.
- The pattern-day-trader rule is not applied to crypto.
- An untradable symbol is skipped for the cycle. Alpaca's supported list can change; the default pairs above are the liquid majors. Add a thinner pair with `CRYPTO_WATCHLIST` if you want it.

## Guardrails

- Paper only unless `LIVE_TRADING=yes-i-understand-the-risk`. Crypto uses the same switch and the same Alpaca keys. Leave it unset to stay on paper
- Equity watchlist symbols only, whole shares, long or short. Crypto pairs only, fractional qty, long only
- Gross exposure counts longs and shorts by absolute value. On a margin account the order can use day-trade buying power; a cash account cannot
- Closing a long or covering a short is still allowed after the open cap
- Every new long or short needs a stop on the correct side of the price. The loss if it fills has to fit in the remaining daily loss budget. The stop is a resting Alpaca order
- The equity daily loss halt closes equities, shorts included, and stops equity entries until tomorrow. Crypto positions are left open
- Closes equities 10 minutes before the bell. Crypto is not flattened then
- Shorts only when the account can short (margin multiplier at least 2) and the symbol is shortable, marginable, and easy to borrow
- Under $25,000, a new day trade is blocked once the account is flagged pattern-day-trader or already has 3 day trades. A paper account over $25,000 is not blocked by that rule. Closing is still allowed

Other equity settings: `WATCHLIST`, `CYCLE_MINUTES`, `OPENING_RANGE_MINUTES`, `FALLBACK_TIME`,
`CLAUDE_MODEL`, `MAX_POSITION_PCT`, `MAX_OPEN_POSITIONS`, `MAX_GROSS_EXPOSURE_PCT`,
`MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`.

Crypto settings, all optional. Defaults are the fee-aware book, not the stock profile.
`CRYPTO_ENABLED`, `CRYPTO_CYCLE_MINUTES` (1), `CRYPTO_BAR_MINUTES` (15), `CRYPTO_WATCHLIST`,
`CRYPTO_MAX_POSITION_PCT` (12), `CRYPTO_MAX_OPEN_POSITIONS` (3), `CRYPTO_MAX_GROSS_EXPOSURE_PCT` (40),
`CRYPTO_MAX_TRADES_PER_DAY` (12; `0` or `none` = unlimited),
`CRYPTO_DAILY_LOSS_LIMIT_PCT` (3), `CRYPTO_ENTRIES_PER_CYCLE` (1),
`CRYPTO_MIN_STOP_PCT` (1.5), `CRYPTO_MAX_STOP_PCT` (3), `CRYPTO_ATR_PERIOD` (14), `CRYPTO_ATR_MULT` (1.5),
`CRYPTO_MIN_REWARD_RISK` (2), `CRYPTO_TARGET_R` (2.5), `CRYPTO_MIN_TARGET_PCT` (2.5),
`CRYPTO_TAKER_FEE_PCT` (0.25), `CRYPTO_SPREAD_BUFFER_PCT` (0.10), `CRYPTO_MAX_SPREAD_PCT` (0.20),
`CRYPTO_TRAIL_ARM_PCT` (1.25), `CRYPTO_COOLDOWN_MINUTES` (30), `CRYPTO_STOP_LIMIT_BAND_PCT` (0.5),
`CRYPTO_MOMENTUM_BARS` (8), `CRYPTO_RANGE_BARS` (20), `CRYPTO_MIN_RVOL` (1),
`CRYPTO_EMA_FAST` (9), `CRYPTO_EMA_SLOW` (20), `CRYPTO_EMA_SLOPE_BARS` (3),
`CRYPTO_MIN_NOTIONAL`, `CRYPTO_CASH_BUFFER_PCT`, `CRYPTO_ACCOUNT_LOG_MINUTES`.
Stock `MAX_*` and `DAILY_LOSS_LIMIT_PCT` do not change these. `MAX_TRADES_PER_DAY` is the equity cap only.

## Event blackout (new stock entries)

`event_blackout.py` skips NEW stock entries around scheduled macro releases and on a stock's earnings day. Exits, stops, targets, trailing stops, and end-of-day flattening never consult it, so open positions stay managed during a blackout. A blocked entry is logged as `blocked` with the reason `macro_blackout:<event>` or `earnings_blackout:<symbol>`, and `/api/state` shows the current state under `event_blackout`.

Macro releases (America/New_York), blocked from 15 minutes before to 15 minutes after by default:

| Release | Time (ET) | Default window (ET) | During regular hours? |
| --- | --- | --- | --- |
| FOMC rate decision + press conference | 2:00 PM, 2:30 PM | 1:45 PM to 2:45 PM | yes |
| FOMC minutes | 2:00 PM | 1:45 PM to 2:15 PM | yes |
| CPI | 8:30 AM | 8:15 AM to 8:45 AM | no (pre-market) |
| Jobs report (NFP) | 8:30 AM | 8:15 AM to 8:45 AM | no (pre-market) |
| PCE (Personal Income and Outlays) | 8:30 AM | 8:15 AM to 8:45 AM | no (pre-market) |

The built-in dates run from December 2026 through 2027 (Fed, BLS, and BEA schedules checked Dec 19, 2026). The 2027 FOMC dates are tentative, and the 2027 minutes dates follow the Fed's three-week rule. With the default 15 minutes, the 8:30 AM releases never block a regular-hours entry; they only matter if `MACRO_BLACKOUT_MINUTES` is 60 or more. 10:00 AM releases such as ISM or JOLTS are not built in; add them with `MACRO_BLACKOUT_EVENTS`.

Earnings: a stock gets no new entries on its earnings date (ET calendar day). ETFs (SPY, QQQ, IWM, SOXL, TQQQ, ...) are skipped. Dates come from `EARNINGS_BLACKOUT_OVERRIDES` first, otherwise from the public stockanalysis.com quote page, looked up at most once per symbol per ET day in a background thread with a 5-second timeout. If the lookup fails, times out, or has not finished yet, the symbol trades normally (fail open). When the page still shows the last report ("Earnings Date") instead of the next one ("Est. Earnings"), no future day is blocked for that symbol until the next date appears or an override is set. The page gives no before-open / after-close time, so the day after an after-close report is not blocked unless `EARNINGS_BLACKOUT_NEXT_DAY=true`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `EVENT_BLACKOUT_ENABLED` | `true` | Master switch for both checks |
| `MACRO_BLACKOUT_MINUTES` | `15` | Minutes before and after each macro release |
| `MACRO_BLACKOUT_EVENTS` | empty | Ad-hoc events: `ISM@2027-01-05T10:00;JOLTS@2027-01-06T10:00` (naive times are ET) or a JSON list |
| `EARNINGS_BLACKOUT_ENABLED` | `true` | Earnings-day check |
| `EARNINGS_BLACKOUT_OVERRIDES` | empty | Manual dates, e.g. `NVDA:2027-02-24,AAPL:2027-01-29` |
| `EARNINGS_BLACKOUT_NEXT_DAY` | `false` | Also skip the next trading day after a report |
| `EARNINGS_LOOKUP_ENABLED` | `true` | Public earnings-date lookup |
| `EARNINGS_LOOKUP_TIMEOUT_SECONDS` | `5` | Lookup timeout |

## Railway

No new required variable. Keys, `DASHBOARD_PASSWORD`, and `LIVE_TRADING` stay as they are.
Leave `LIVE_TRADING` unset to stay on paper. Do not set `AGGRESSION` if you want the
aggressive stock defaults: unset means `high`. Crypto turns on with its own fee-aware
defaults, not that stock profile. Set `CRYPTO_ENABLED=false` to run stocks only.

Optional crypto tuning, same place as the other variables: `CRYPTO_CYCLE_MINUTES`,
`CRYPTO_BAR_MINUTES`, `CRYPTO_WATCHLIST`, and the `CRYPTO_MAX_*` / `CRYPTO_DAILY_LOSS_LIMIT_PCT`
caps. Unset means the fee-aware defaults in the crypto section, not the stock profile.
`CRYPTO_WATCHLIST` symbols can be `BTC/USD` or `BTCUSD`. `CRYPTO_MAX_TRADES_PER_DAY=0`
(or `none`) removes the daily open cap.

If the service already has `WATCHLIST` or `CYCLE_MINUTES`, those override the new defaults.
Delete `WATCHLIST` to scan the 20 names, and delete `CYCLE_MINUTES` (or set it to `1`) for
a one-minute cycle. Set `AGGRESSION=low` to put the old conservative book back without a deploy.

Shorts still need the Alpaca paper account to allow them. A blocked order, a decline, and a
fallback entry all show in the agent feed.

## Costs

The equity loop on a 1-minute cycle is about 390 model calls per regular session (6.5 hours).
The crypto loop does not call the model. It still wakes about once a minute to manage
stops (about 1,440 local passes a day, including weekends) and scores 15-minute bars,
and it makes 0 Anthropic calls. Weekends are 0 model calls. Check the
Anthropic console after day one and set a monthly spend limit. To cut the equity calls:
`AGGRESSION=low`, `CYCLE_MINUTES=5`, or `CLAUDE_MODEL=claude-haiku-5-5`. That does not slow
crypto; set `CRYPTO_CYCLE_MINUTES` or `CRYPTO_ENABLED=false` for the crypto book.

## Backtest expectancy by setup

`backtest.py` replays bars through the same setup scoring the live loops use
(`market.signals_for` for stocks, `crypto_market.signals_for` for crypto). It
does not place orders and it does not read `LIVE_TRADING`.

```bash
python backtest.py --mode both --days 30
python backtest.py --mode stocks --days 10 --symbols SPY,QQQ --stock-slippage-pct 0.02
python backtest.py --mode crypto --days 14 --crypto-fee-pct 0.25 --crypto-spread-pct 0.10 --json bt.json --csv bt.csv
python backtest.py --mode stocks --bars session.json
```

`--days` is the Alpaca lookback. `--symbols` overrides the live watchlist.
`--bars` is a JSON object of symbol to bars (`t/o/h/l/c/v`) and makes no
network call. Stocks default to $0 commission; add `--stock-slippage-pct` for
a per-side haircut and `--stock-commission` for a per-share fee. Crypto
defaults to the live taker fee (`CRYPTO_TAKER_FEE_PCT`, 0.25% per side) plus
the spread buffer (`CRYPTO_SPREAD_BUFFER_PCT`, 0.10% round trip), about 0.60%
round trip. Stops, targets, the crypto trail, the crypto cooldown, and the
position and daily-loss limits are applied. The table is overall, by asset
class, and by setup name: trades, win rate, average win, average loss, average
R, profit factor, expectancy, net P&L, and max drawdown.

## Per-setup P&L

Each closed stock or crypto trade is stored with its setup, asset class,
symbol, side, prices, qty, realized P&L, fee estimate, R, and exit reason
(`stop`, `target`, `trail`, `eod`, `halt`, `manual`). The file is
`setup_pnl.json` (or `SETUP_PNL_FILE`) and reloads after a restart. A close
logs `setup_pnl` with that setup's running stats. About every five minutes,
while any trade has closed, the process also logs `setup_pnl_summary`.

The dashboard panel **Per-setup P&L** and `GET /api/state` (`setup_pnl`) show
the same breakdown. Both use the dashboard password.

## Stocks and Crypto paper balances (virtual books)

One Alpaca paper account is split into two virtual sub-balances, **Stocks**
and **Crypto**, shown side by side at the top of the dashboard. Each book has
its own equity, cash, deployed value, day P&L, total P&L, and realized and
unrealized P&L. The strategies are unchanged. What changes is what each engine
sizes against:

* Stock sizing, the per-position and gross caps, open-position count, the
  stop-risk check, and the daily loss halt use the **Stocks** book's equity,
  cash, and day P&L. Margin buying power is scaled to the book's share of the
  account and never exceeds Alpaca's real figure. PDT still uses the real
  account equity.
* Crypto sizing, USD cash, the per-pair and gross caps, and the percent daily
  loss halt use the **Crypto** book. The fee-inclusive crypto P&L attribution
  still reads the real account equity.
* A stock loss no longer halts crypto, and a crypto loss no longer halts stocks.

How the books are kept: on first start each book gets its allocation (50/50 of
Alpaca equity by default). Positions that were already open stay with their
asset class, so the book's cash starts at allocation minus their market value.
After that, every real Alpaca fill (FILL account activities) moves only its own
book's cash, which captures every kind of exit: model closes, stops, targets,
trails, broker-side bracket stops, end-of-day and halt flattens, and manual
closes in Alpaca. Crypto sells also pay the configured taker fee estimate.
Equity is cash plus open market value; realized P&L is total P&L minus
unrealized. Each book re-anchors its day P&L at the ET date change.
The dashboard and `GET /api/state` (`books.stocks`, `books.crypto`,
`books.reconciliation`) also show the combined virtual equity next to the real
Alpaca equity and the drift between them.

| Variable | Default | Meaning |
| --- | --- | --- |
| `VIRTUAL_BOOKS_ENABLED` | on | `0` goes back to whole-account sizing |
| `VIRTUAL_BOOKS_FILE` | `virtual_books.json` | where the books are saved |
| `EQUITY_HISTORY_FILE` | `virtual_books_history.json` next to the books file | where the equity curves and trade markers are saved |
| `STOCK_ALLOCATION_PCT` / `CRYPTO_ALLOCATION_PCT` | 50 / 50 | percent of Alpaca equity at first start |
| `BOOK_BASE_CAPITAL` | `50000` | fixed trading base per book (used when no STOCK/CRYPTO override is set and the account can fund at least 90% of both bases) |
| `VIRTUAL_BOOKS_RESET_TOKEN` | unset | change it to rebuild both books once at their base with empty vaults (see Profit vaults) |
| `STOCK_STARTING_EQUITY` / `CRYPTO_STARTING_EQUITY` | unset | dollar amounts; win over the percents |

The allocation is read once, when the books are first created. To re-split,
delete the books file (or point `VIRTUAL_BOOKS_FILE` at a new path) and
restart. On Railway, put the file on a volume (for example
`VIRTUAL_BOOKS_FILE=/data/virtual_books.json`) or a redeploy starts a fresh
split from the current equity.

### Live equity charts

Under the two paper balance cards the dashboard draws a live **Stocks Equity**
and **Crypto Equity** chart side by side (stacked on a phone). Each book keeps
its own persisted curve:

* a starting point when the books are created (or on the first sync after this
  feature is deployed), then a point at most every 5 seconds, and only if a
  minute passed or equity moved by $0.50 or more; every fill forces a point;
* one trade marker per Alpaca fill (entry or exit) with symbol, side, qty,
  price, realized P&L (exits, net of the crypto taker fee), reason, setup, and
  the book's equity, drawn on the curve and shown in a hover tooltip (ET);
* the curve is green above the period baseline and red below it, with a dashed
  baseline; the `1H` / `1D` / `7D` / `ALL` buttons pick the period, and the
  choice survives the 10-second refresh and page reloads. The Stocks Equity
  chart draws regular-session candles only (weekdays 9:30 AM ET to the close,
  skipping overnight, weekends, and NYSE holidays) so closed hours do not fill
  the plot. Isolated one-snapshot fill holes that snap back on the next print
  are left off the display; a loss that stays is kept. Flat or barely moved
  stretches, including a slow drift across neighboring quiet buckets, are
  drawn as one continuous straight line instead of a row of dots.

The history is written next to `VIRTUAL_BOOKS_FILE`
(`virtual_books_history.json`), so with `VIRTUAL_BOOKS_FILE=/data/virtual_books.json`
on Railway it persists on the same volume with no new variable. Old points are
thinned (full resolution for 24 hours, then 5-minute and 30-minute buckets, hard
cap 3000 points per book, 1000 markers) so the file and the API payload stay
small. `GET /api/state` adds `books.stocks.chart` and `books.crypto.chart`
(`points`, `markers`, `baseline`, counts); every existing field is unchanged.
Recording is read-only: it never changes cash, sizing, risk, stops, or orders.

## Honest notes

Paper profits often don't survive real fills, fees and slippage, and most day traders lose
money. Shorts can lose more than the entry price if a stop slips. Let it run on paper for
weeks and judge it by the stats page, not by how smart the reasoning sounds. The pattern
day trader rule is enforced under $25,000; check Alpaca's current rules before going live.


## Profit vaults

Each book trades a fixed base (`BOOK_BASE_CAPITAL`, default $50,000). Every
closing fill realizes P&L against an average cost basis (net of the crypto
taker fee). Realized profit that lifts the book above its base is swept into
that book's **vault** on the close; unrealized gains are never swept. Vault
money is never used for sizing, exposure, cash, or the daily-loss percent.
Losses come out of trading money and the vault never refills it, so after a
loss later profits rebuild the base first and only the excess is swept again.
Every sweep is saved with the books (`ts`, `book`, `amount`, `symbol`,
`fill_id`, `trade_pnl`, `vault_after`). `GET /api/state` shows
`base_capital`, `trading_equity`, `vault_balance`, `total` and
`recent_sweeps` per book, plus `books.combined`; `equity` stays the book total
(trading + vault) so the Alpaca reconciliation still adds up.

### One-time rebuild after an Alpaca paper reset

Set `VIRTUAL_BOOKS_RESET_TOKEN` to a value the books file has not seen (for
example `alpaca-reset-2026-12-13`). On the next refresh, once Alpaca reports at
least 90% of the combined bases in equity, both books are rebuilt at their base
with empty vaults; the old books, equity history and setup P&L files are kept
as `*.pre-reset-<UTC stamp>.json` beside the originals. The token is stored in
the books file, so restarts and redeploys with the same value never rebuild
again. Until Alpaca can fund the books (reset not done, new keys not set) the
rebuild waits and `books.reconciliation.reset_pending` says why.

## Learning loop (learning.py)

The bot studies its own closed trades (per book, per setup, per symbol and per hour, with recent trades weighted more) and adapts:

- **Stocks:** each Grok cycle gets a short "your track record" block (best and worst setups and symbols plus up to four one-line lessons). The 10:30 fallback ranks working setups first and skips clearly losing combos.
- **Crypto:** after 8+ trades, a setup or setup x symbol with clearly negative expectancy is paused. After a 48 h cooldown one probe trade at 1/4 size is allowed; a winning probe re-enables it at 1/2 size. Weak combos trade at 1/2 size. Candidates are ranked by learned edge.
- **Lessons:** a background thread asks the model for one line per new closed trade (batched, deduped, capped at 30) into lessons.json next to the ledger.
- **Nightly review (4:20 PM ET, weekdays):** replays recent bars with backtest.py, tries one-step tweaks to a few non-risk entry filters, and keeps one only if it beats the current setting out of sample by a clear margin. Accepted tweaks live in learning.json.

Learning never raises size (the multiplier is clamped to 0..1) and never touches risk limits, stops, targets, halts, the profit vaults, or paper/live mode. Turn it off with LEARNING_ENABLED=0, or only the filter tweaks with LEARNING_TUNING=0.

## Fractional-Kelly sizing (optional, off by default)

`KELLY_SIZING=1` adds a second shrink-only multiplier after the learning gates.
Each setup's closed trades (last 30 days) are split in time: the first 70% and
the last 30% (held out). A setup is *proven* only if it has at least 12 trades,
at least 4 held-out trades, a positive Kelly edge (`p - (1 - p) / b`, with `b` =
average win / average loss, measured as % of position notional) in both halves,
and a profit in the held-out half. Otherwise it is sized to 0.

A proven setup is sized at `KELLY_FRACTION` (default 0.25, quarter-Kelly) of the
held-out Kelly, using the Wilson lower bound of the held-out win rate (never
below half the raw held-out Kelly). That risk fraction is turned into a position
size by dividing by the average loss as a % of notional, then compared with the
setup's current position size. The multiplier is clamped to [0, 1], so Kelly can
only keep or shrink today's size.

A setup with too little history is *unproven*. `KELLY_UNPROVEN=explore` (default)
trades it at 1/4 size so it can still build a record; `keep` leaves today's size;
`zero` stands it down. A learning probe trade is not changed by Kelly.

Stocks: the cap is applied to opening orders in `Trader._submit_open`, and the
setup is read from the order reason. Crypto: the multiplier is applied in the
crypto entry loop. Risk limits, stops, targets, `LIVE_TRADING` and paper mode are
not touched. The dashboard learning panel shows each setup's Kelly multiplier,
marked "preview only" while the switch is off.
