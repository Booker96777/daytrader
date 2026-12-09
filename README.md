# Agentic Daytrader

Claude trades a paper stock account on its own. Every 5 minutes during market hours it
pulls candles, quotes and headlines, reasons about what it sees, and buys, sells or sits out.
A password-protected dashboard shows your paper balance, trade stats and the agent's thinking,
and you can open it from your phone anywhere.

## Files

```
app.py        start here: runs the agent + the dashboard in one process
agent.py      the loop: wakes Claude, gives it tools, runs what it asks for
risk.py       hard limits every order must pass. Claude can't bypass these
broker.py     talks to Alpaca (market data, account, orders, history)
stats.py      turns filled orders into trades, win rate, P&L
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
- **Open positions** and **closed trades** (buys matched to sells)
- **Agent feed**: every thought, trade, blocked order and plan
- **CLOSE ALL**: kill switch that sells everything immediately

Balance and trade stats come straight from Alpaca, so they're the real record of the
account. The agent feed resets if the server restarts.

## Guardrails (defaults; change by adding variables)

- Paper only unless `LIVE_TRADING=yes-i-understand-the-risk`
- Watchlist symbols only, long only, whole shares
- Max 10% of equity per position, 4 positions, 20 trades a day
- Down 2% on the day → closes everything and stops until tomorrow
- Closes everything 10 minutes before the bell (no overnight holds)

Other settings: `WATCHLIST`, `CYCLE_MINUTES`, `CLAUDE_MODEL`, `MAX_POSITION_PCT`,
`MAX_OPEN_POSITIONS`, `MAX_TRADES_PER_DAY`, `DAILY_LOSS_LIMIT_PCT`.

## Costs

~78 agent cycles a day at 5 minutes, each a few Claude calls. Check usage in the Anthropic
console after day one. To cut it: `CYCLE_MINUTES=15` or `CLAUDE_MODEL=claude-haiku-5-5`.
Set a monthly spend limit in the Anthropic console so there are no surprises.

## Honest notes

Paper profits often don't survive real fills, fees and slippage, and most day traders lose
money. Let it run on paper for weeks and judge it by the stats page, not by how smart the
reasoning sounds. Day trading rules (like pattern day trader limits) can apply to real
margin accounts; check Alpaca's current rules before going live.
