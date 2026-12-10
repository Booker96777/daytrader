# Agentic Daytrader

Claude trades a paper stock account on its own. On the default (aggressive) setting it wakes
every minute during market hours, scores the whole watchlist in one batched pull, and is told
to take the trade. It can buy, sell, short, or cover. A password-protected dashboard shows
your paper balance, trade stats and the agent's thinking, and you can open it from your phone.

## Files

```
app.py        start here: runs the agent + the dashboard in one process
agent.py      the loop: wakes Claude, gives it tools, runs what it asks for
risk.py       hard limits every order must pass. Claude can't bypass these
broker.py     talks to Alpaca (market data, account, orders, history)
market.py     VWAP, opening range, and the per-symbol snapshot
stats.py      turns filled orders into long and short round trips, win rate, P&L
static/       the dashboard page
config.py     every setting, read from environment variables / .env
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

The agent waits while the market is closed and starts trading at 9:30 ET on its own.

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
- **CLOSE ALL**: kill switch that flattens everything immediately, shorts included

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

## Guardrails

- Paper only unless `LIVE_TRADING=yes-i-understand-the-risk`
- Watchlist symbols only, whole shares, long or short
- Gross exposure counts longs and shorts by absolute value. On a margin account the order can use day-trade buying power; a cash account cannot
- Closing a long or covering a short is still allowed after the open cap
- Every new long or short needs a stop on the correct side of the price. The loss if it fills has to fit in the remaining daily loss budget. The stop is a resting Alpaca order
- The daily loss halt closes everything, shorts included, and stops until tomorrow
- Closes everything 10 minutes before the bell
- Shorts only when the account can short (margin multiplier at least 2) and the symbol is shortable, marginable, and easy to borrow
- Under $25,000, a new day trade is blocked once the account is flagged pattern-day-trader or already has 3 day trades. A paper account over $25,000 is not blocked by that rule. Closing is still allowed

Other settings: `WATCHLIST`, `CYCLE_MINUTES`, `OPENING_RANGE_MINUTES`, `FALLBACK_TIME`,
`CLAUDE_MODEL`, `MAX_POSITION_PCT`, `MAX_OPEN_POSITIONS`, `MAX_GROSS_EXPOSURE_PCT`,
`MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`.

## Railway

No new required variable. Keys, `DASHBOARD_PASSWORD`, and `LIVE_TRADING` stay as they are.
Leave `LIVE_TRADING` unset to stay on paper. Do not set `AGGRESSION` if you want the new
aggressive defaults: unset means `high`.

If the service already has `WATCHLIST` or `CYCLE_MINUTES`, those override the new defaults.
Delete `WATCHLIST` to scan the 20 names, and delete `CYCLE_MINUTES` (or set it to `1`) for
a one-minute cycle. Set `AGGRESSION=low` to put the old conservative book back without a deploy.

Shorts still need the Alpaca paper account to allow them. A blocked order, a decline, and a
fallback entry all show in the agent feed.

## Costs

A 1-minute cycle is about 390 model calls a day, and the prompt now includes a ranked signal
list. Check the Anthropic console after day one and set a monthly spend limit. To cut it:
`AGGRESSION=low`, `CYCLE_MINUTES=5`, or `CLAUDE_MODEL=claude-haiku-5-5`.

## Honest notes

Paper profits often don't survive real fills, fees and slippage, and most day traders lose
money. Shorts can lose more than the entry price if a stop slips. Let it run on paper for
weeks and judge it by the stats page, not by how smart the reasoning sounds. The pattern
day trader rule is enforced under $25,000; check Alpaca's current rules before going live.
