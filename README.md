# Agentic Daytrader

Claude trades a paper stock account on its own. On the default (aggressive) setting it wakes
every minute during market hours, scores the whole watchlist in one batched pull, and is told
to take the trade. It can buy, sell, short, or cover. A password-protected dashboard shows
your paper balance, trade stats and the agent's thinking, and you can open it from your phone.

## Files

```
app.py          start here: equity agent, 24/7 crypto engine, and the dashboard
agent.py        equity loop: wakes Claude during US market hours
crypto_agent.py crypto loop: long-only, runs nights and weekends, no model calls
crypto_market.py  24/7 VWAP, rolling range, and long-only setup scores
crypto_risk.py  crypto size, exposure, and the ET-day loss halt
risk.py         hard limits every equity order must pass
broker.py       Alpaca market data, account, equity orders, and crypto orders
market.py       equity VWAP, opening range, and the per-symbol snapshot
clocks.py       time comparisons that never mix a clock time with a string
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
| Crypto entries / cycle | 1 | 1 | 2 |
| Crypto opens / day | 20 | 25 | unlimited |
| Crypto rolling range | 60 bars | 45 bars | 30 bars |

Crypto uses the same percentages and the same daily loss number. Its daily open cap is separate from `MAX_TRADES_PER_DAY`: unlimited on `high` (set `CRYPTO_MAX_TRADES_PER_DAY` to add one; `0` or `none` keeps it unlimited). Its position slots are its own, so a full stock book does not block a crypto entry. See below.

## Crypto, 24/7

`CRYPTO_ENABLED` defaults to on. Set it to `false` (or `0` / `off`) to run stocks only. `CRYPTO_CYCLE_MINUTES` defaults to the aggression profile (1 minute on `high`, 2 on `normal`, 5 on `low`). Setting `CYCLE_MINUTES` for stocks does not change the crypto cycle.

The crypto engine is a second thread in the same process. It does not wait for the US cash session, it does not flatten at 15:50 ET, and it does not call Claude. The equity loop can be inside a model turn and crypto still places and manages orders. The dashboard stays on the main thread.

Default watchlist (`CRYPTO_WATCHLIST` overrides it). Alpaca's trading API and crypto data API both use the slash form. `BTCUSD` in the env var is normalized to `BTC/USD`.

`BTC/USD, ETH/USD, SOL/USD, DOGE/USD, AVAX/USD, LINK/USD, LTC/USD, BCH/USD, UNI/USD, AAVE/USD, XRP/USD, DOT/USD`

Long only. Setups, scored on 1-minute crypto bars and the latest crypto quote. VWAP resets at midnight ET so overnight hours count. A near-miss is half size when the profile allows it (`normal` and `high`). From a flat book the engine takes the best signal that passes risk instead of sitting out.

- **Rolling-range breakout.** Break of the prior N-bar high (N is 30 on `high`). Stop back through the level. Target 1.5R.
- **1-minute momentum.** Break of the prior N-bar high (N is 5 on `high`). Stop just beyond it.
- **VWAP reclaim.** Cross back above the ET-day VWAP.
- **EMA 9/20 bullish cross** with price on the VWAP side, and an **EMA9 pullback** in an uptrend.
- **Mean reversion** when price is stretched below VWAP and stalls. Target VWAP, via the same 1.5R target math.
- No shorts, no opening-range clock, and no 10:30 fallback clock. The flat-book entry is the fallback, and it runs at 3am the same way it runs at noon.

Sizing matches stocks: 25% of equity per pair on `high`, up to 8 concurrent crypto positions, 150% gross for the crypto book, done for the day at -5%. On `high` there is no daily open cap, so the book can keep trading overnight; `low` and `normal` still stop at 20 and 25 new opens per ET day, and `CRYPTO_MAX_TRADES_PER_DAY` overrides that (`0` or `none` means unlimited). Those are dedicated caps. Stocks keep their own 8 slots, their own gross cap, and their own `MAX_TRADES_PER_DAY`. The two books together can reach twice the profile gross cap.

A crypto buy spends USD cash, not margin buying power. Before the order is sent, size is cut to cash still available after earlier buys in the same cycle, minus a small slippage buffer (`CRYPTO_CASH_BUFFER_PCT`, default 0.5%). If the remainder is under the minimum notional or quantity, the buy is skipped instead of being rejected by Alpaca. Quantities are fractional and floored to the asset's trade increment, so a value such as `2200.414820568` is submitted as that exact decimal rather than a binary float Alpaca will not accept. Orders below Alpaca's minimum qty or the $1 minimum notional (`CRYPTO_MIN_NOTIONAL`) are skipped.

Every few minutes (`CRYPTO_ACCOUNT_LOG_MINUTES`, default 5), and when cash changes, the loop logs `crypto_account` with equity, cash, buying power, the account's day P&L, and unrealized P&L for the crypto book and the stock book. That line is the paper P&L record in the runtime logs. The crypto daily loss below is a separate counter.

The crypto daily loss is the crypto book's own P&L since midnight ET, including Saturday and Sunday. It is not Alpaca's equity-session day P&L. Hitting it flattens crypto only and pauses new crypto entries until the next ET date. A stock daily-loss halt still flattens stocks only. After a restart the ET-day baseline is reloaded from `crypto_state.json`.

### Alpaca crypto constraints

Checked against the alpaca-py enums shipped with this app:

- Crypto order types are market, limit, and stop_limit. There is no stop-market and no trailing-stop order.
- Crypto order class is simple only. Bracket, OTO, and OCO are equity-only, so a crypto entry cannot carry an equity-style bracket stop.
- Time in force is `gtc` or `ioc`. Market orders are sent IOC. The protective order is a GTC sell stop-limit, with the limit a little under the stop so it can fill.
- The engine also checks the stop, the target, and a software trail every cycle. The trail ratchets one initial risk behind the peak and never loosens. Replacing the resting stop-limit cancels the old order first (it holds quantity). Between that cancel and the new ack, the software stop is the protection.
- Closing a crypto position cancels open orders on that pair first, then closes. If Alpaca answers `held_for_orders` / insufficient qty, it cancels again and retries. The symbol in the URL is encoded (`BTC%2FUSD`); a raw slash is a different path and the close never arrives.
- Crypto is long-only. A sell with no long is rejected in code before it is sent.
- The pattern-day-trader rule is not applied to crypto.
- An untradable symbol is skipped for the cycle. Alpaca's supported list can change; the default pairs above are the liquid ones paper accounts usually have.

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

Crypto settings, all optional: `CRYPTO_ENABLED`, `CRYPTO_CYCLE_MINUTES`, `CRYPTO_WATCHLIST`,
`CRYPTO_MAX_POSITION_PCT`, `CRYPTO_MAX_OPEN_POSITIONS`, `CRYPTO_MAX_GROSS_EXPOSURE_PCT`,
`CRYPTO_MAX_TRADES_PER_DAY` (`0` or `none` = unlimited; the `high` default),
`CRYPTO_DAILY_LOSS_LIMIT_PCT`, `CRYPTO_ENTRIES_PER_CYCLE`,
`CRYPTO_MIN_NOTIONAL`, `CRYPTO_CASH_BUFFER_PCT`, `CRYPTO_ACCOUNT_LOG_MINUTES`.
An explicit `MAX_POSITION_PCT`, `MAX_OPEN_POSITIONS`, `MAX_GROSS_EXPOSURE_PCT`, or
`DAILY_LOSS_LIMIT_PCT` applies to crypto too, unless the matching `CRYPTO_*` variable is set.
`MAX_TRADES_PER_DAY` is the equity cap only.

## Railway

No new required variable. Keys, `DASHBOARD_PASSWORD`, and `LIVE_TRADING` stay as they are.
Leave `LIVE_TRADING` unset to stay on paper. Do not set `AGGRESSION` if you want the new
aggressive defaults: unset means `high`. Crypto turns on with those defaults. Set
`CRYPTO_ENABLED=false` to keep the previous stocks-only behavior without a code change.

Optional crypto tuning, same place as the other variables: `CRYPTO_CYCLE_MINUTES`,
`CRYPTO_WATCHLIST`, and the `CRYPTO_MAX_*` / `CRYPTO_DAILY_LOSS_LIMIT_PCT` caps. Unset
means "match the aggression profile", except `CRYPTO_MAX_TRADES_PER_DAY`: unset on
`high` is unlimited. `CRYPTO_WATCHLIST` symbols can be `BTC/USD` or `BTCUSD`.

If the service already has `WATCHLIST` or `CYCLE_MINUTES`, those override the new defaults.
Delete `WATCHLIST` to scan the 20 names, and delete `CYCLE_MINUTES` (or set it to `1`) for
a one-minute cycle. Set `AGGRESSION=low` to put the old conservative book back without a deploy.

Shorts still need the Alpaca paper account to allow them. A blocked order, a decline, and a
fallback entry all show in the agent feed.

## Costs

The equity loop on a 1-minute cycle is about 390 model calls per regular session (6.5 hours).
The crypto loop does not call the model: a 1-minute crypto cycle is about 1,440 local passes
a day, including weekends, and 0 Anthropic calls. Weekends are 0 model calls. Check the
Anthropic console after day one and set a monthly spend limit. To cut the equity calls:
`AGGRESSION=low`, `CYCLE_MINUTES=5`, or `CLAUDE_MODEL=claude-haiku-5-5`. That does not slow
crypto; set `CRYPTO_CYCLE_MINUTES` or `CRYPTO_ENABLED=false` for the crypto book.

## Honest notes

Paper profits often don't survive real fills, fees and slippage, and most day traders lose
money. Shorts can lose more than the entry price if a stop slips. Let it run on paper for
weeks and judge it by the stats page, not by how smart the reasoning sounds. The pattern
day trader rule is enforced under $25,000; check Alpaca's current rules before going live.
