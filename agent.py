"""The agentic daytrader. Every few minutes Claude looks at the market, reasons,
and uses tools to trade. Run:  python agent.py      (Ctrl+C to stop)"""
import json
import time
from datetime import datetime, timedelta

import anthropic

import config
from broker import Broker
from risk import RiskManager

SYSTEM_PROMPT = f"""You are an intraday trading agent managing a {'LIVE' if config.LIVE else 'PAPER'} US stock account.

Each cycle you wake up, look at the market with your tools, decide, and act. Then call finish_cycle.

How you trade:
- Day trades only. Everything is closed automatically {config.FLATTEN_MINUTES_BEFORE_CLOSE} minutes before the bell.
- Only these symbols: {", ".join(config.WATCHLIST)}. Long only (no shorting).
- Trade only when you see a clear edge: a trend with volume, a breakout or breakdown of a level,
  a reaction to news. "No trade" is a perfectly good decision, and usually the right one.
- Before every buy, decide your exit: a stop price and a target. Write them in your reasoning
  and in finish_cycle notes, then honor them on later cycles (sell if the stop is hit).
- Cut losers fast, let winners run a little. Don't average down.
- Hard limits are enforced in code: max {config.MAX_POSITION_PCT}% of equity per position,
  max {config.MAX_OPEN_POSITIONS} positions, max {config.MAX_TRADES_PER_DAY} trades/day,
  stop for the day at -{config.DAILY_LOSS_LIMIT_PCT}%. If an order is blocked, read why and adjust.

Keep reasoning short and concrete: what you see, what you'll do, why."""

TOOLS = [
    {"name": "get_account", "description": "Equity, cash, buying power and today's P&L.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_positions", "description": "Open positions with entry price and unrealized P&L.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_bars", "description": "Recent OHLCV candles for one symbol (oldest first).",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string"},
         "minutes": {"type": "integer", "enum": [1, 5, 15], "description": "Candle size"},
         "count": {"type": "integer", "description": "How many candles, max 120"}},
         "required": ["symbol"]}},
    {"name": "get_quote", "description": "Latest bid/ask for one symbol.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}},
                      "required": ["symbol"]}},
    {"name": "get_news", "description": "Latest headlines for some symbols.",
     "input_schema": {"type": "object", "properties": {
         "symbols": {"type": "array", "items": {"type": "string"}}}, "required": ["symbols"]}},
    {"name": "place_order", "description": "Market order. Checked against risk limits first.",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string"}, "qty": {"type": "integer"},
         "side": {"type": "string", "enum": ["buy", "sell"]},
         "reason": {"type": "string", "description": "Why, including stop and target for buys"}},
         "required": ["symbol", "qty", "side", "reason"]}},
    {"name": "finish_cycle", "description": "End this cycle. Notes carry over to your next cycle.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "One or two sentences on what you did"},
         "notes": {"type": "string", "description": "Open plans: stops, targets, setups to watch"}},
         "required": ["summary", "notes"]}},
]


def log(kind, **data):
    entry = {"ts": datetime.now().isoformat(timespec="seconds"), "type": kind, **data}
    with open(config.LOG_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"[{entry['ts'][11:]}] {kind}: {json.dumps(data)[:200]}")


class Trader:
    def __init__(self, broker=None, client=None):
        self.broker = broker or Broker()
        self.client = client or anthropic.Anthropic(api_key=config.ANTHROPIC_KEY)
        self.risk = RiskManager()
        self.notes = "No open plans yet."
        self.recent = []  # last few cycle summaries

    # ---- tool dispatch --------------------------------------------------
    def run_tool(self, name, args):
        b = self.broker
        if name == "get_account":
            return b.account()
        if name == "get_positions":
            return b.positions()
        if name == "get_bars":
            return b.bars(args["symbol"].upper(), args.get("minutes", 5), min(args.get("count", 60), 120))
        if name == "get_quote":
            return b.quote(args["symbol"].upper())
        if name == "get_news":
            return b.headlines([s.upper() for s in args["symbols"]])
        if name == "place_order":
            return self.place_order(args)
        return {"error": f"unknown tool {name}"}

    def place_order(self, args):
        symbol, qty, side = args["symbol"].upper(), args["qty"], args["side"]
        q = self.broker.quote(symbol)
        price = q["ask"] if side == "buy" else q["bid"]
        if not price:
            return {"blocked": "No live quote available right now."}
        acct, pos = self.broker.account(), self.broker.positions()
        reason = self.risk.check_order(symbol, qty, side, price, acct, pos)
        if reason:
            log("blocked", symbol=symbol, qty=qty, side=side, why=reason)
            return {"blocked": reason}
        result = self.broker.market_order(symbol, qty, side)
        self.risk.record_trade()
        log("trade", symbol=symbol, qty=qty, side=side, price=price, reason=args.get("reason", ""), **result)
        return {"submitted": True, "approx_price": price, **result}

    # ---- one agent cycle ------------------------------------------------
    def cycle(self, clock):
        acct = self.broker.account()
        if self.risk.check_daily_loss(acct):
            log("halted", why=self.risk.halted_reason)
            if self.broker.positions():
                self.broker.close_all()
                log("flatten", why="daily loss limit")
            return

        history = "\n".join(f"- {s}" for s in self.recent[-5:]) or "- (first cycle today)"
        user_msg = (f"Time: {clock['now']}. Market closes {clock['next_close']}.\n"
                    f"Trades used today: {self.risk.trades_today}/{config.MAX_TRADES_PER_DAY}.\n"
                    f"Your recent cycles:\n{history}\n\nYour notes from last cycle:\n{self.notes}\n\n"
                    "Look at the market and decide what to do.")
        messages = [{"role": "user", "content": user_msg}]
        log("cycle_start", equity=acct["equity"], day_pnl=round(acct["day_pnl"], 2))

        for _ in range(config.MAX_TOOL_STEPS):
            resp = self.client.messages.create(model=config.MODEL, max_tokens=2000,
                                               system=SYSTEM_PROMPT, tools=TOOLS, messages=messages)
            messages.append({"role": "assistant", "content": resp.content})
            results, done = [], False
            for block in resp.content:
                if block.type == "text" and block.text.strip():
                    log("thought", text=block.text.strip())
                elif block.type == "tool_use":
                    if block.name == "finish_cycle":
                        self.notes = block.input.get("notes", self.notes)
                        self.recent.append(f"{clock['now'][11:16]} {block.input.get('summary', '')}")
                        log("summary", summary=block.input.get("summary", ""), notes=self.notes)
                        out, done = {"ok": True}, True
                    else:
                        try:
                            out = self.run_tool(block.name, block.input)
                        except Exception as e:  # report errors back to the agent
                            out = {"error": str(e)}
                        if block.name != "place_order":
                            log("tool", name=block.name, input=block.input)
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": json.dumps(out, default=str)[:12000]})
            if done or resp.stop_reason != "tool_use":
                return
            messages.append({"role": "user", "content": results})
        log("summary", summary="Hit the tool-step limit for this cycle.", notes=self.notes)

    # ---- main loop ------------------------------------------------------
    def run(self):
        log("start", mode="LIVE" if config.LIVE else "PAPER", model=config.MODEL, watchlist=config.WATCHLIST)
        while True:
            try:
                clock = self.broker.clock()
                self.risk.new_day(clock["_now_dt"].date())
                if not clock["is_open"]:
                    if self.recent:
                        self.recent, self.notes = [], "No open plans yet."
                    log("waiting", next_open=clock["next_open"])
                    time.sleep(300)
                    continue
                to_close = clock["_next_close_dt"] - clock["_now_dt"]
                if to_close <= timedelta(minutes=config.FLATTEN_MINUTES_BEFORE_CLOSE):
                    if self.broker.positions():
                        self.broker.close_all()
                        log("flatten", why="end of day")
                    time.sleep(60)
                    continue
                self.cycle(clock)
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log("error", error=str(e))
            time.sleep(config.CYCLE_MINUTES * 60)


if __name__ == "__main__":
    if not (config.ALPACA_KEY and config.ALPACA_SECRET and config.ANTHROPIC_KEY):
        raise SystemExit("Missing keys. Copy .env.example to .env and fill it in (see README).")
    if config.LIVE:
        print("!!! LIVE TRADING WITH REAL MONEY. Ctrl+C now if that's not what you want. !!!")
        time.sleep(10)
    try:
        Trader().run()
    except KeyboardInterrupt:
        print("\nStopped. Open positions are left as they are; close them in the dashboard or Alpaca.")
