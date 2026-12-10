"""The agentic daytrader. Every few minutes Claude looks at the market, reasons,
and uses tools to trade. Run:  python agent.py      (Ctrl+C to stop)"""
import json
import time
from datetime import datetime, timedelta

import anthropic

import config
import market
from broker import Broker
from risk import RiskManager, order_intent, signed_qty

_GROSS = config.MAX_OPEN_POSITIONS * config.MAX_POSITION_PCT

SYSTEM_PROMPT = f"""You are an intraday trading agent managing a {'LIVE' if config.LIVE else 'PAPER'} US stock account.

Each cycle you wake up with a snapshot of every watchlist symbol, decide, and act. Then call finish_cycle.

How you trade:
- Day trades only, long or short. Everything is closed automatically {config.FLATTEN_MINUTES_BEFORE_CLOSE} minutes before the bell, including shorts.
- Only these symbols: {", ".join(config.WATCHLIST)}. The snapshot already covers all of them. Call get_bars only for a name you are about to trade.
- Long: buy to open, sell to close. Short: sell to open, buy to cover. Never flip a position in one order; close it, then open the other side next cycle.
- Trade only when one of the setups below is actually there, in either direction. A down day is when you look for shorts, not a reason to sit out. If none of the setups is there, do nothing.
- Every new position needs a stop and a target on the order. The stop is submitted as a resting broker stop: below entry for a long, above entry for a short. Size it so the loss at the stop fits in the remaining daily loss room. Do not send a second order just because price touched that stop.
- You may exit early at the target or if the setup invalidates. A manual exit cancels the resting stop first.
- Cut losers fast, let winners run a little. Don't average down or add to a loser.
- Hard limits apply to longs and shorts the same way and are enforced in code: max {config.MAX_POSITION_PCT:g}% of equity per position, max {config.MAX_OPEN_POSITIONS} positions, gross exposure max {_GROSS:g}% of equity, max {config.MAX_TRADES_PER_DAY} new opens per day, done for the day at -{config.DAILY_LOSS_LIMIT_PCT:g}%. Shorts also have to be easy to borrow on a margin account. If an order is blocked, read why and adjust.

Setups. The opening range (OR) is the high and low from 9:30–10:00 ET. VWAP is the session volume-weighted average, already in the snapshot. R is the distance from entry to stop. Prior-day high and low are labeled "yday".

1. Opening-range breakout (long) or breakdown (short). Only after the range is complete. Enter when price breaks the OR high and holds above it (long), or breaks the OR low and holds below it (short), ideally with rel volume above 1. Stop: back inside the range, just beyond the broken level. Target: 1.5R to 2R, or one range-height past the break.
2. Breakout or breakdown continuation. Price has already cleared the OR or the prior-day high/low, pulled back to that level, and held (broken resistance acting as support, or broken support as resistance). Enter when it resumes in the break direction. Stop: back through the level. Target: 1.5R to 2R.
3. Failed-breakout reversal. Price pokes through a level (OR or session/prior-day high or low) and comes back inside. A failed break above is a short; a failed break below is a long. Enter on the failure back through the level. Stop: beyond the poke extreme. Target: the other side of the range, or 1.5R.
4. VWAP reclaim (long) or rejection (short). Reclaim: price was below VWAP, crosses above, and holds on a pullback. Rejection: price was above VWAP, loses it, and stays below. Enter on that hold. Stop: back through VWAP. Target: the session extreme in that direction, or 1.5R to 2R.
5. Mean reversion from an extended move. Only when extension is about 2 or more (price is at least two average bars away from VWAP) and the last closes stall instead of making new extremes. Short the extension above VWAP, or long the extension below. Stop: beyond the extension extreme. Target: VWAP. Skip this when the last closes are still pushing with the trend.

Keep reasoning short and concrete: what you see across the list, which setup if any, the stop and target, and why."""

TOOLS = [
    {"name": "get_account", "description": "Equity, cash, buying power, today's P&L, and whether shorting is enabled.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_positions", "description": "Open positions. qty is negative for shorts; side is long or short. Includes entry and unrealized P&L.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_snapshot", "description": "Batch snapshot of every watchlist symbol: last, VWAP, opening range, prior day, extension, shortable. Already included at the start of the cycle.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_bars", "description": "Recent OHLCV candles for one symbol (oldest first). Use only for a name you are about to trade.",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string"},
         "minutes": {"type": "integer", "enum": [1, 5, 15], "description": "Candle size"},
         "count": {"type": "integer", "description": "How many candles, max 120"}},
         "required": ["symbol"]}},
    {"name": "get_quote", "description": "Latest bid/ask for one symbol.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}},
                      "required": ["symbol"]}},
    {"name": "get_news", "description": "Latest headlines. Pass specific symbols, or omit for the whole watchlist.",
     "input_schema": {"type": "object", "properties": {
         "symbols": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "place_order", "description": "Market order. Opening a long or a short requires stop (and should include target). Buy opens/adds a long or covers a short. Sell closes a long or opens/adds a short. Checked against risk limits first. The stop is sent to the broker.",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string"}, "qty": {"type": "integer"},
         "side": {"type": "string", "enum": ["buy", "sell"]},
         "stop": {"type": "number", "description": "Required on a new long or short. Below entry for longs, above entry for shorts."},
         "target": {"type": "number", "description": "Target price. Above entry for longs, below entry for shorts."},
         "reason": {"type": "string", "description": "Setup name, why it qualifies, stop and target"}},
         "required": ["symbol", "qty", "side", "reason"]}},
    {"name": "finish_cycle", "description": "End this cycle. Notes carry over to your next cycle.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "One or two sentences on what you did"},
         "notes": {"type": "string", "description": "Open plans: symbol, long/short, stop, target, setups to watch"}},
         "required": ["summary", "notes"]}},
]


def log(kind, **data):
    entry = {"ts": datetime.now().isoformat(timespec="seconds"), "type": kind, **data}
    with open(config.LOG_FILE, "a") as f:
        f.write(json.dumps(entry) + "\n")
    print(f"[{entry['ts'][11:]}] {kind}: {json.dumps(data)[:200]}")


def format_headlines(items):
    if not items:
        return "(none)"
    lines = []
    for h in items[:8]:
        symbols = ",".join(h.get("symbols") or [])
        lines.append(f"- {h.get('time', '')} {symbols}: {str(h.get('headline', ''))[:160]}")
    return "\n".join(lines)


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
        if name == "get_snapshot":
            return b.watchlist_snapshot(config.WATCHLIST)
        if name == "get_bars":
            return b.bars(args["symbol"].upper(), args.get("minutes", 5), min(args.get("count", 60), 120))
        if name == "get_quote":
            return b.quote(args["symbol"].upper())
        if name == "get_news":
            symbols = [s.upper() for s in args.get("symbols") or config.WATCHLIST]
            return b.headlines(symbols)
        if name == "place_order":
            return self.place_order(args)
        return {"error": f"unknown tool {name}"}

    def place_order(self, args):
        symbol, qty, side = args["symbol"].upper(), args["qty"], args["side"]
        stop, target = args.get("stop"), args.get("target")
        q = self.broker.quote(symbol)
        price = (q.get("ask") if side == "buy" else q.get("bid")) if q else None
        if not price:
            return {"blocked": "No live quote available right now."}
        acct, pos = self.broker.account(), self.broker.positions()
        held_pos = next((p for p in pos if p["symbol"] == symbol), None)
        held = signed_qty(held_pos)
        opening_short = False
        try:
            opening_short = side == "sell" and order_intent(side, held, qty) == "open"
        except (TypeError, ValueError):
            opening_short = False
        asset = None
        if opening_short:
            try:
                asset = self.broker.asset_info(symbol)
            except Exception as e:
                asset = {"error": str(e)}
        reason = self.risk.check_order(symbol, qty, side, price, acct, pos, stop=stop, asset=asset)
        if reason:
            log("blocked", symbol=symbol, qty=qty, side=side, why=reason)
            return {"blocked": reason}
        intent = order_intent(side, held, qty)
        try:
            if intent == "close":
                result = self._submit_close(symbol, qty, side, held)
            else:
                result = self.broker.market_order(symbol, qty, side, stop=stop, intent="open")
                if stop is not None:
                    self.risk.record_stop(symbol, stop)
        except Exception as e:
            log("error", error=f"{symbol} {side} {qty}: {e}")
            return {"error": str(e)}
        if intent == "open":
            self.risk.record_trade()
        log("trade", symbol=symbol, qty=qty, side=side, price=price, stop=stop, target=target,
            intent=intent, reason=args.get("reason", ""), **result)
        return {"submitted": True, "approx_price": price, "intent": intent, **result}

    def _submit_close(self, symbol, qty, side, held):
        """Cover a short or sell a long. Cancels the resting stop so it can't fill too.

        If the exit itself fails, the previous stop is put back on the full size.
        A partial exit re-arms the stop for whatever is still open.
        """
        stop = self.risk.stops.get(symbol)
        self.broker.cancel_open_orders(symbol)
        remaining = abs(held) - float(qty)
        try:
            if remaining <= 1e-6:
                self.broker.close_position(symbol)
                self.risk.clear_stop(symbol)
                return {"order_id": "close-position", "status": "submitted"}
            result = self.broker.market_order(symbol, qty, side, intent="close")
        except Exception:
            self._rearm_stop(symbol, held, stop)
            raise
        if remaining > 0:
            self._rearm_stop(symbol, remaining if held > 0 else -remaining, stop)
        return result

    def _rearm_stop(self, symbol, held, stop):
        if stop is None or abs(held) <= 0:
            return
        exit_side = "buy" if held < 0 else "sell"
        try:
            self.broker.stop_order(symbol, int(round(abs(held))), exit_side, stop)
        except Exception as e:
            log("error", error=f"{symbol} is open without a stop: {e}")

    def _context(self):
        """One batched pass over the watchlist. Failures are reported, not fatal."""
        try:
            rows = self.broker.watchlist_snapshot(config.WATCHLIST)
            snap = market.format_snapshot(rows)
        except Exception as e:
            log("error", error=f"snapshot failed: {e}")
            snap = f"(snapshot failed: {e})"
        try:
            news = format_headlines(self.broker.headlines(config.WATCHLIST, limit=8))
        except Exception as e:
            log("error", error=f"news failed: {e}")
            news = "(headlines unavailable)"
        if self.risk.stops:
            stops = "\n".join(f"- {sym} stop {px:g}" for sym, px in sorted(self.risk.stops.items()))
        else:
            stops = "(none recorded this session; a broker stop from before a restart may still be resting)"
        return snap, news, stops

    # ---- one agent cycle ------------------------------------------------
    def cycle(self, clock):
        acct = self.broker.account()
        if self.risk.check_daily_loss(acct):
            log("halted", why=self.risk.halted_reason)
            if self.broker.positions():
                self.broker.close_all()
                log("flatten", why="daily loss limit")
            return

        snap, news, stops = self._context()
        history = "\n".join(f"- {s}" for s in self.recent[-5:]) or "- (first cycle today)"
        user_msg = (
            f"Time: {clock['now']}. Market closes {clock['next_close']}.\n"
            f"New opens today: {self.risk.trades_today}/{config.MAX_TRADES_PER_DAY}.\n"
            f"Your recent cycles:\n{history}\n\nYour notes from last cycle:\n{self.notes}\n\n"
            f"Stops recorded this session:\n{stops}\n\n"
            f"Watchlist snapshot (all {len(config.WATCHLIST)} symbols, one batched pull):\n{snap}\n\n"
            f"Headlines:\n{news}\n\n"
            "Look at every symbol above and decide what to do."
        )
        messages = [{"role": "user", "content": user_msg}]
        log("cycle_start", equity=acct["equity"], day_pnl=round(acct["day_pnl"], 2),
            symbols=len(config.WATCHLIST))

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
    def step(self, clock):
        """One pass of the session loop. Returns how many seconds to sleep."""
        self.risk.new_day(clock["_now_dt"].date())
        if not clock["is_open"]:
            if self.recent:
                self.recent, self.notes = [], "No open plans yet."
            log("waiting", next_open=clock["next_open"])
            return 300
        to_close = clock["_next_close_dt"] - clock["_now_dt"]
        if to_close <= timedelta(minutes=config.FLATTEN_MINUTES_BEFORE_CLOSE):
            if self.broker.positions():
                self.broker.close_all()
                log("flatten", why="end of day")
            return 60
        self.cycle(clock)
        return config.CYCLE_MINUTES * 60

    def run(self):
        log("start", mode="LIVE" if config.LIVE else "PAPER", model=config.MODEL, watchlist=config.WATCHLIST)
        while True:
            try:
                delay = self.step(self.broker.clock())
            except KeyboardInterrupt:
                raise
            except Exception as e:
                log("error", error=str(e))
                delay = config.CYCLE_MINUTES * 60
            time.sleep(delay)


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
