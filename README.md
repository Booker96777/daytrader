# Agentic Daytrader

Claude trades a paper stock account on its own. Every 5 minutes during market hours it
scans the whole watchlist in one batched pull (quotes, VWAP, opening range), reads headlines,
and can buy, sell, short, or cover. A password-protected dashboard shows your paper balance,
trade stats and the agent's thinking, and you can open it from your phone anywhere.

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

Each cycle scores every name on the watchlist from one bars request and one quotes request,
instead of asking the model to pull candles symbol by symbol. Whether a name can be shorted
is looked up once and cached. The default list is liquid large-cap and index names:

`SPY, QQQ, IWM, AAPL, NVDA, MSFT, TSLA, AMD`

Set `WATCHLIST` to a comma-separated list to override it (for example `WATCHLIST=SPY,QQQ`).
A long list costs more tokens per cycle because the whole snapshot is pasted into the prompt.
The model may still request candles for a single name it is about to trade.

Longs and shorts use the same setups. A short is a sell while flat (or already short); a
cover is a buy against an open short. The agent will not flip a long into a short in one order.

Setups it is allowed to take, in either direction:

- **Opening-range breakout / breakdown.** After 10:00 ET, enter through the 9:30–10:00 high (long) or low (short). Stop just back inside the range. Target 1.5R to 2R.
- **Continuation.** After a break of the opening range or the prior day's high/low, enter the first pullback that holds the level. Stop back through the level. Target 1.5R to 2R.
- **Failed-breakout reversal.** Price pokes through a level and comes back in. Short the failed break above, or buy the failed break below. Stop beyond the poke. Target the other side of the range, or 1.5R.
- **VWAP reclaim / rejection.** Buy a hold back above VWAP, or short a hold back below it. Stop through VWAP. Target the session extreme, or 1.5R to 2R.
- **Mean reversion.** Only when price is about two or more average bars away from VWAP and the move is stalling. Fade back toward VWAP. Stop beyond the extreme. Target VWAP. It is told to skip this on a clean trend.

R is the distance from entry to the stop. VWAP is computed from session candles as
(high + low + close) / 3, weighted by volume. It uses Alpaca's IEX feed, so it can sit
a little off a full-market VWAP.

## Guardrails (defaults; change by adding variables)

- Paper only unless `LIVE_TRADING=yes-i-understand-the-risk`
- Watchlist symbols only, whole shares, long or short
- Max 10% of equity per position, 4 positions, 40% gross exposure (longs and shorts counted by absolute value)
- 20 new opens a day. Closing a long or covering a short is still allowed after that, so a position is never stuck open because the counter ran out
- Every new long or short must include a stop on the correct side of the price (below for longs, above for shorts). The loss if that stop fills has to fit in what's left of the daily loss budget. The stop is sent to Alpaca as a resting order, not just a note
- Down 2% on the day → closes everything (covers shorts too) and stops until tomorrow
- Closes everything 10 minutes before the bell (no overnight holds)
- Shorts only when the Alpaca account has shorting enabled and margin buying power (multiplier of at least 2), and the symbol is shortable, marginable, and easy to borrow. Hard-to-borrow names are blocked
- Under $25,000 equity, a new day trade is blocked once the account is flagged pattern-day-trader or already has 3 day trades in the window. Closing an existing position is still allowed

Other settings: `WATCHLIST`, `CYCLE_MINUTES`, `CLAUDE_MODEL`, `MAX_POSITION_PCT`,
`MAX_OPEN_POSITIONS`, `MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`.

## Railway

No new required variable. Keys, `DASHBOARD_PASSWORD`, and `LIVE_TRADING` stay as they are.
Leave `LIVE_TRADING` unset (or anything other than `yes-i-understand-the-risk`) to stay on paper.

`WATCHLIST` is optional. If the service already has it set, that value wins over the new
default — edit or delete it in the service variables to scan `SPY, QQQ, IWM, AAPL, NVDA, MSFT, TSLA, AMD`.
If it is unset, the next deploy uses that default on its own. Nothing else has to be changed
for shorts; the paper account has to actually allow them (Alpaca paper margin accounts usually do).
If a short comes back blocked, the agent feed shows the reason.

## Costs

~78 agent cycles a day at 5 minutes, each a few Claude calls. Check usage in the Anthropic
console after day one. To cut it: `CYCLE_MINUTES=15` or `CLAUDE_MODEL=claude-haiku-5-5`.
Set a monthly spend limit in the Anthropic console so there are no surprises.

## Honest notes

Paper profits often don't survive real fills, fees and slippage, and most day traders lose
money. Shorts can lose more than the entry price if a stop slips. Let it run on paper for
weeks and judge it by the stats page, not by how smart the reasoning sounds. The pattern
day trader rule is enforced under $25,000; check Alpaca's current rules before going live.
