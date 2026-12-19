"""The agentic daytrader. Every few minutes Claude looks at the market, reasons,
and uses tools to trade. Run:  python agent.py      (Ctrl+C to stop)"""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config
import learning
import llm
import research
import event_blackout
import market
import virtual_books
from broker import Broker, fit_stop, held_for_orders, stop_rejection_base
from clocks import as_time
from risk import RiskManager, order_intent, shares_for, signed_qty

_LOG_LOCK = threading.Lock()

_ET = ZoneInfo("America/New_York")

SYSTEM_PROMPT = f"""You are an intraday trading agent managing a {'LIVE' if config.LIVE else 'PAPER'} US stock account. Aggression is {config.AGGRESSION}.

Each cycle you wake up with a snapshot and a ranked list of signals. Decide, act, and call finish_cycle.

The default is to take the trade. A flat day is a loss. Take the highest-scoring signal in a symbol you are not already in, long or short, unless a hard risk rule would block it. Near signals are partial setups: take them at the smaller size, do not skip them. After an exit, re-enter on the next pass. Only decline when every signal violates a risk rule or the book and the trade cap are full. If you open nothing, finish_cycle must include declined with the specific reason.

How you trade:
- Day trades only, long or short. Everything is closed automatically {config.FLATTEN_MINUTES_BEFORE_CLOSE} minutes before the bell, including shorts.
- Only these symbols: {", ".join(config.WATCHLIST)}. The snapshot already covers all of them. Call get_bars only for a name you are about to trade.
- Long: buy to open, sell to close. Short: sell to open, buy to cover. Never flip a position in one order; close it, then open the other side next cycle.
- Every new position needs a stop and a target on the order. Use the stop and target from the signal. The stop is submitted as a resting broker stop: below entry for a long, above entry for a short. Do not send a second order just because price touched that stop.
- You may exit early at the target. A manual exit cancels the resting stop first. Then look for the next entry. Don't average down.
- Hard limits apply to longs and shorts the same way and are enforced in code: max {config.MAX_POSITION_PCT:g}% of equity per position, max {config.MAX_OPEN_POSITIONS} positions, gross exposure max {config.MAX_GROSS_EXPOSURE_PCT:g}% of equity (margin buying power counts when the account has it), max {config.MAX_TRADES_PER_DAY} new opens per day, done for the day at -{config.DAILY_LOSS_LIMIT_PCT:g}%. Shorts also have to be easy to borrow on a margin account. If an order is blocked, read why, try the next signal, and say so.

Setups, loose enough that a near-miss still counts at smaller size. The opening range is the first {config.OPENING_RANGE_MINUTES} minutes after 9:30 ET. VWAP and the signal list are already computed. R is the distance from entry to stop.

1. Opening-range breakout (long) or breakdown (short). New entries close at 12:00 ET. Longs: once the range is complete, a print through the high is enough (a tag is a near signal). Shorts: require a confirmed hold below the opening-range low AND relative weakness vs SPY/QQQ. Stop: just back through the level. Do NOT exit early at 1.5R—once an or_break trade reaches +1.5R, the engine automatically trails the stop to lock in gains and let winners run.
2. Breakout or breakdown continuation. Price has cleared the opening range, tagged back to the level, and the last bar resumes. Stop: back through the level. Target: 1.5R.
3. Failed-breakout reversal. A poke through the range that comes back in. Short the failed break above, buy the failed break below. Stop: beyond the poke. Target: 1.5R.
4. VWAP reclaim (long) or rejection (short). A cross of VWAP, or a near tag that is moving the right way. Stop: back through VWAP. Target: 1.5R.
5. Mean reversion from an extended move. Price a full extension away from VWAP, or a near extension on this profile. Fade back toward VWAP. Stop: beyond the extreme. Target: VWAP.
6. Momentum. On 1-minute bars, a break of the prior N-bar high (long) or low (short), or a near tag of that level. Stop: just beyond the broken level. Target: 1.5R.
7. EMA 9/20 crossover with price on that side of VWAP. A fresh cross is a full signal; an EMA9 pressing into EMA20 is a near signal. Stop: beyond EMA20. Target: 1.5R.
8. Pullback to EMA9 in trend. Uptrend (EMA9 above EMA20, price above VWAP) dipping into EMA9 is a long. The mirror is a short. Stop: beyond the pullback extreme. Target: 1.5R.
9. Gap-and-go or gap-fade in the open. A gap that holds is go, in the gap direction. A gap that loses the open is fade, back toward the prior close. Stop: other side of the open (go) or beyond the opening extreme (fade). Target: 1.5R.

Keep reasoning short. Name the signal, the size, and the order. If you decline, say which risk rule."""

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
    {"name": "finish_cycle", "description": "End this cycle. If you opened nothing, declined is required: the risk rule that blocked every signal.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string", "description": "One or two sentences on what you did"},
         "notes": {"type": "string", "description": "Open plans: symbol, long/short, stop, target, setups to watch"},
         "declined": {"type": "string", "description": "Why you opened nothing. Leave empty when you did trade."}},
         "required": ["summary", "notes"]}},
]


def _as_dt(value):
    """Timezone-aware datetime. ISO strings are accepted so a clock can't crash a compare."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def log(kind, **data):
    entry = {"ts": datetime.now().isoformat(timespec="seconds"), "type": kind, **data}
    line = json.dumps(entry) + "\n"
    # Equity and crypto each write from their own thread.
    with _LOG_LOCK:
        with open(config.LOG_FILE, "a") as f:
            f.write(line)
    # Railway stdout is the paper-P&L record. The account line is wider than a
    # one-symbol trade and has to survive the console clip intact.
    shown = json.dumps(data)
    if kind != "crypto_account":
        shown = shown[:200]
    print(f"[{entry['ts'][11:]}] {kind}: {shown}")


def format_headlines(items):
    if not items:
        return "(none)"
    lines = []
    for h in items[:8]:
        symbols = ",".join(h.get("symbols") or [])
        lines.append(f"- {h.get('time', '')} {symbols}: {str(h.get('headline', ''))[:160]}")
    return "\n".join(lines)


class Trader:
    def __init__(self, broker=None, client=None, books=None):
        self.broker = broker or Broker()
        # Stocks virtual paper book. None (test doubles, or VIRTUAL_BOOKS_ENABLED=0)
        # keeps the old whole-account sizing.
        self.books = books if books is not None else virtual_books.books_for(self.broker)
        self.client = client or llm.make_client()
        self.risk = RiskManager()
        self.notes = "No open plans yet."
        self.recent = []  # last few cycle summaries
        self._opened_this_cycle = False
        self._last_decline = ""
        self._cycle_now = None
        self._trail_plans = {}
        self._snapshot_by_symbol = {}
        self._benchmark_change_pct = None

    # ---- tool dispatch --------------------------------------------------
    def run_tool(self, name, args):
        b = self.broker
        if name == "get_account":
            return self._account()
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
        pos = self.broker.positions()
        acct = self._account(pos)
        held_pos = next((p for p in pos if p["symbol"] == symbol), None)
        pos = self._stock_positions(pos)
        held = signed_qty(held_pos)
        try:
            intent = order_intent(side, held, qty)
        except (TypeError, ValueError):
            intent = None
        asset = None
        if intent == "open" and side == "sell":
            try:
                asset = self.broker.asset_info(symbol)
            except Exception as e:
                asset = {"error": str(e)}
        if intent == "close":
            outcome = self._submit_close_order(symbol, qty, side, held, stop, acct, pos, asset)
        else:
            try:
                outcome = self._submit_open(symbol, qty, side, stop, acct, pos, asset,
                                            args_reason=args.get("reason"))
            except Exception as e:
                log("error", error=f"{symbol} {side} {qty}: {e}")
                return {"error": str(e)}
        if not outcome.get("ok"):
            return outcome
        result, stop, price = outcome["result"], outcome["stop"], outcome["price"]
        intent = outcome["intent"]
        if intent == "open":
            self.risk.record_trade()
            self._opened_this_cycle = True
            self._register_trail_plan(symbol, side, price, stop, args.get("reason", ""))
        elif intent == "close" and abs(float(qty)) >= abs(held) - 1e-8:
            self._trail_plans.pop(symbol, None)
        log("trade", symbol=symbol, qty=qty, side=side, price=price, stop=stop, target=target,
            intent=intent, reason=args.get("reason", ""), **result)
        # Observability only. A ledger failure must not change the order that already went out.
        try:
            from setup_pnl import track_stock_order
            track_stock_order(
                intent, symbol, qty, side, price, stop, target, args.get("reason", ""),
                held_pos)
        except Exception:
            pass
        return {"submitted": True, "approx_price": price, "intent": intent, **result}

    def _account(self, positions=None):
        """Account snapshot for sizing and risk, scoped to the Stocks book.

        Equity, cash, day P&L, and buying power become the Stocks book's own
        figures (never more than Alpaca really allows). The real numbers stay
        under alpaca_* keys. Falls back to the whole account if the book fails.
        """
        acct = self.broker.account()
        books = getattr(self, "books", None)
        if books is None:
            return acct
        try:
            pos = positions if positions is not None else (self.broker.positions() or [])
            books.refresh(self.broker, account=acct, positions=pos)
            return books.scope_account("stocks", acct, pos)
        except Exception as e:
            log("error", error=f"stocks book unavailable, using the whole account: {e}")
            return acct

    def _stock_positions(self, positions):
        """With virtual books on, crypto lives in its own book and does not count here."""
        if getattr(self, "books", None) is None:
            return positions
        return [p for p in positions or [] if not config.is_crypto_position(p)]

    def _quote_price(self, symbol, side):
        q = self.broker.quote(symbol) or {}
        price = q.get("ask") if side == "buy" else q.get("bid")
        return q, price

    def _blocked(self, symbol, qty, side, why):
        log("blocked", symbol=symbol, qty=qty, side=side, why=why)
        return {"blocked": why}

    def _submit_close_order(self, symbol, qty, side, held, stop, acct, pos, asset):
        _q, price = self._quote_price(symbol, side)
        if not price:
            return self._blocked(symbol, qty, side, "No live quote available right now.")
        reason = self.risk.check_order(symbol, qty, side, price, acct, pos, stop=stop, asset=asset)
        if reason:
            return self._blocked(symbol, qty, side, reason)
        try:
            result = self._submit_close(symbol, qty, side, held)
        except Exception as e:
            if held_for_orders(e):
                log("error", error=(
                    f"{symbol} {side} {qty}: close failed because a resting order holds the shares: {e}"
                ))
            else:
                log("error", error=f"{symbol} {side} {qty}: {e}")
            return {"error": str(e)}
        return {"ok": True, "result": result, "stop": stop, "price": price, "intent": "close"}

    def _now_et(self):
        if self._cycle_now is not None:
            return _as_dt(self._cycle_now).astimezone(_ET)
        return datetime.now(_ET)

    def _or_break_gate(self, symbol, side, reason):
        """Enforce or_break noon cutoff and short relative-weakness gate."""
        try:
            from setup_pnl import canonical_setup
            setup = canonical_setup(None, reason or "")
        except Exception:
            return None
        if setup != "or_break":
            return None
        cutoff = config.OR_BREAK_CUTOFF
        if (cutoff is not None and self._cycle_now is not None
                and not market._before_or_break_cutoff(self._now_et(), cutoff)):
            label = cutoff.strftime("%H:%M") if hasattr(cutoff, "strftime") else str(cutoff)
            return f"or_break entries are closed at/after {label} ET."
        if side == "sell" and config.OR_SHORT_REQUIRE_RW and self._benchmark_change_pct is not None:
            row = self._snapshot_by_symbol.get(symbol)
            if row is not None and not market.or_short_relative_weakness(
                symbol, row, self._benchmark_change_pct, config.OR_SHORT_MIN_RW_PCT
            ):
                return (
                    f"or_break short blocked: {symbol} ({row.get('change_pct')}%) does not show "
                    f"relative weakness vs SPY/QQQ ({self._benchmark_change_pct:.2f}%)."
                )
        return None

    def _register_trail_plan(self, symbol, side, entry, stop, reason):
        if not config.OR_BREAK_TRAIL or stop in (None, "") or not entry:
            return
        try:
            from setup_pnl import canonical_setup
            if canonical_setup(None, reason or "") != "or_break":
                return
            entry_f, stop_f = float(entry), float(stop)
        except Exception:
            return
        risk = abs(entry_f - stop_f)
        if risk <= 0:
            return
        pos_side = "short" if side == "sell" else "long"
        plan = {
            "setup": "or_break", "side": pos_side, "entry": entry_f,
            "stop": stop_f, "initial_stop": stop_f, "initial_risk": risk,
        }
        if pos_side == "long":
            plan["peak"] = entry_f
        else:
            plan["trough"] = entry_f
        self._trail_plans[symbol] = plan

    def _recover_trail_plan(self, symbol, pos):
        """Recover an or_break trail plan from setup_pnl.opens after a restart."""
        try:
            from setup_pnl import get_ledger
            lot = (get_ledger().opens or {}).get(f"stock:{symbol}")
        except Exception:
            return None
        if not lot or lot.get("setup") != "or_break":
            return None
        stop_v = lot.get("stop")
        init_v = lot.get("initial_stop") if lot.get("initial_stop") not in (None, "") else stop_v
        entry_v = lot.get("entry") or pos.get("avg_entry")
        if stop_v in (None, "") or init_v in (None, "") or not entry_v:
            return None
        entry_f, stop_f, init_f = float(entry_v), float(stop_v), float(init_v)
        risk = abs(entry_f - init_f)
        if risk <= 0:
            return None
        pos_side = "short" if str(pos.get("side") or lot.get("side") or "long").lower() == "short" else "long"
        plan = {
            "setup": "or_break", "side": pos_side, "entry": entry_f,
            "stop": stop_f, "initial_stop": init_f, "initial_risk": risk,
        }
        if pos_side == "long":
            plan["peak"] = max(entry_f, float(pos.get("price") or entry_f))
        else:
            plan["trough"] = min(entry_f, float(pos.get("price") or entry_f))
        self._trail_plans[symbol] = plan
        return plan

    def _replace_trailing_stop(self, symbol, qty, exit_side, new_stop):
        if hasattr(self.broker, "replace_stop"):
            return self.broker.replace_stop(symbol, qty, exit_side, new_stop)
        if hasattr(self.broker, "cancel_open_orders"):
            self.broker.cancel_open_orders(symbol)
        return self.broker.stop_order(symbol, qty, exit_side, new_stop)

    def _manage_or_break_trails(self):
        """Trail stops on open or_break stock positions once unrealized profit reaches +1.5R."""
        if not config.OR_BREAK_TRAIL:
            return
        try:
            positions = self._stock_positions(self.broker.positions())
        except Exception as e:
            log("error", error=f"trail check skipped: {e}")
            return
        held_syms = set()
        for pos in positions or []:
            qty = signed_qty(pos)
            if abs(qty) <= 0:
                continue
            sym = str(pos.get("symbol") or "").upper()
            held_syms.add(sym)
            price = float(pos.get("price") or 0)
            if price <= 0:
                continue
            plan = self._trail_plans.get(sym) or self._recover_trail_plan(sym, pos)
            if not plan or plan.get("setup") != "or_break":
                continue
            before = float(plan["stop"])
            market.ratchet_stock_stop(
                plan, price,
                arm_r=config.OR_BREAK_TRAIL_ARM_R,
                trail_r=config.OR_BREAK_TRAIL_OFFSET_R,
            )
            after = float(plan["stop"])
            improved = (after > before + 1e-9) if plan["side"] == "long" else (after < before - 1e-9)
            if not improved:
                continue
            exit_side = "buy" if plan["side"] == "short" else "sell"
            shares = int(round(abs(qty)))
            if shares < 1:
                continue
            try:
                self._replace_trailing_stop(sym, shares, exit_side, after)
            except Exception as e:
                plan["stop"] = before
                log("error", error=f"{sym} trailing stop update failed: {e}")
                continue
            self.risk.record_stop(sym, after)
            try:
                from setup_pnl import get_ledger
                get_ledger().update_stop(symbol=sym, asset_class="stock", stop=after)
            except Exception:
                pass
            log("stock_trail", symbol=sym, side=plan["side"], stop=after,
                initial_stop=plan["initial_stop"], price=price,
                peak=plan.get("peak"), trough=plan.get("trough"))
        for sym in list(self._trail_plans):
            if sym not in held_syms:
                self._trail_plans.pop(sym, None)

    def _kelly_cap(self, symbol, qty, side, reason):
        """Shrink a stock opening order by its setup's Kelly multiplier (never grow it).

        Returns (qty, block_reason). Any failure leaves the order as it was.
        """
        try:
            from setup_pnl import canonical_setup
            setup = canonical_setup(None, reason or "")
            gate_status = learning.gate("stocks", setup, symbol).get("status")
            k = learning.kelly_factor("stocks", setup, gate_status)
            if k >= 1:
                return qty, None
            if k <= 0:
                return qty, f"Kelly sizing: {setup} has no proven out-of-sample edge, standing down."
            capped = int(float(qty) * k)
            if capped < 1:
                return qty, f"Kelly sizing: {setup} at {k:g}x rounds below 1 share."
            if capped < float(qty):
                log("kelly_resize", symbol=symbol, setup=setup, requested=qty, qty=capped,
                    multiplier=k)
            return capped, None
        except Exception as e:
            log("error", error=f"Kelly sizing skipped for {symbol}: {e}")
            return qty, None

    def _submit_open(self, symbol, qty, side, stop, acct, pos, asset, args_reason=None):
        """Open only after the stop is on the safe side of a fresh quote.

        Account and asset lookups happen before the quote so the check is as
        close as possible to the submit. If Alpaca still rejects the stop
        against its own base price, nudge by at most one cent or block.
        """
        q, price = self._quote_price(symbol, side)
        if not price:
            return self._blocked(symbol, qty, side, "No live quote available right now.")
        if side in ("buy", "sell") and stop not in (None, ""):
            fitted, why = fit_stop(side, stop, q.get("bid"), q.get("ask"))
            if why:
                return self._blocked(symbol, qty, side, why)
            stop = fitted
        why = self._or_break_gate(symbol, side, args_reason)
        if why:
            return self._blocked(symbol, qty, side, why)
        if learning.KELLY_ENABLED:
            qty, why = self._kelly_cap(symbol, qty, side, args_reason)
            if why:
                return self._blocked(symbol, qty, side, why)
        # Event blackout: scheduled macro releases (FOMC, CPI, jobs, PCE) and
        # the symbol's earnings day block NEW entries only. Fails open.
        why = event_blackout.stock_entry_block(symbol, now=self._cycle_now)
        if why:
            return self._blocked(symbol, qty, side, why)
        # Research hook: macro blackouts / avoid list block, bias can only
        # shrink (multiplier clamped to [0, 1]). No-op without an active brief.
        qty, why = research.apply_stock_entry(symbol, qty, side, now=self._cycle_now)
        if why:
            return self._blocked(symbol, qty, side, why)
        reason = self.risk.check_order(symbol, qty, side, price, acct, pos, stop=stop, asset=asset)
        if reason:
            return self._blocked(symbol, qty, side, reason)
        try:
            result = self.broker.market_order(symbol, qty, side, stop=stop, intent="open")
        except Exception as e:
            recovered = self._recover_rejected_stop(
                e, symbol, qty, side, stop, acct, pos, asset)
            if recovered is None:
                raise
            if not recovered.get("ok"):
                return recovered
            result, stop, price = recovered["result"], recovered["stop"], recovered["price"]
        if stop is not None:
            self.risk.record_stop(symbol, stop)
        return {"ok": True, "result": result, "stop": stop, "price": price, "intent": "open"}

    def _recover_rejected_stop(self, exc, symbol, qty, side, stop, acct, pos, asset):
        """One retry when Alpaca's base price is a tick through the stop we sent."""
        base = stop_rejection_base(exc)
        if base is None or stop in (None, ""):
            return None
        bid = base if side == "sell" else None
        ask = base if side == "buy" else None
        fitted, why = fit_stop(side, stop, bid, ask)
        if fitted is None or abs(float(fitted) - float(stop)) <= 1e-9:
            why = why or (
                f"Stop {float(stop):.2f} was rejected against the live price {base:.2f}. "
                "Setup invalidated by the live quote."
            )
            return self._blocked(symbol, qty, side, why)
        reason = self.risk.check_order(symbol, qty, side, base, acct, pos, stop=fitted, asset=asset)
        if reason:
            return self._blocked(symbol, qty, side, reason)
        try:
            result = self.broker.market_order(symbol, qty, side, stop=fitted, intent="open")
        except Exception as retry_error:
            again = stop_rejection_base(retry_error)
            if again is None:
                raise
            _fitted, why = fit_stop(
                side, fitted, again if side == "sell" else None, again if side == "buy" else None)
            why = why or (
                f"Stop {float(fitted):.2f} was rejected against the live price {again:.2f}. "
                "Setup invalidated by the live quote."
            )
            return self._blocked(symbol, qty, side, why)
        return {"ok": True, "result": result, "stop": fitted, "price": base}

    def _submit_close(self, symbol, qty, _side, held):
        """Cover a short or sell a long. The close cancels the resting stop first.

        A partial exit re-arms the stop for whatever is still open. If the close
        itself fails because a resting order still holds the shares, the old
        stop is still there: do not stack another one or call the position naked.
        Any other failure puts the previous stop back on the full size.
        """
        stop = self.risk.stops.get(symbol)
        remaining = abs(held) - float(qty)
        full = remaining <= 1e-6
        try:
            result = self.broker.close_position(symbol, qty=None if full else qty)
        except Exception as e:
            if not held_for_orders(e):
                self._rearm_stop(symbol, held, stop)
            raise
        if full:
            self.risk.clear_stop(symbol)
            return result
        self._rearm_stop(symbol, remaining if held > 0 else -remaining, stop)
        return result

    def _rearm_stop(self, symbol, held, stop):
        if stop is None or abs(held) <= 0:
            return
        exit_side = "buy" if held < 0 else "sell"
        try:
            self.broker.stop_order(symbol, int(round(abs(held))), exit_side, stop)
        except Exception as e:
            if held_for_orders(e):
                log("error", error=(
                    f"{symbol} stop was not replaced; a resting order still holds the shares: {e}"
                ))
            else:
                log("error", error=f"{symbol} is open without a stop: {e}")

    def _context(self, account):
        """One batched pass over the watchlist. Failures are reported, not fatal."""
        signals = []
        try:
            rows = self.broker.watchlist_snapshot(config.WATCHLIST)
            self._snapshot_by_symbol = {
                str(r.get("symbol") or "").upper(): r for r in rows or [] if isinstance(r, dict)
            }
            self._benchmark_change_pct = market.benchmark_change(rows)
            snap = market.format_snapshot(rows)
            signals = market.rank_signals(rows)
            for sig in signals:
                factor = sig["size_factor"]
                sig["qty"] = shares_for(sig["entry"], sig["stop"], account, factor)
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
        return snap, news, stops, signals

    def _clock_et(self, clock):
        raw = clock.get("_now_dt")
        if raw is None:
            raw = clock["now"]
        return _as_dt(raw).astimezone(_ET)

    def _flat(self):
        return not any(abs(signed_qty(p)) > 0 for p in self.broker.positions())

    def _maybe_fallback(self, clock, signals):
        """Force a reduced entry if nothing is on by 10:30, and re-enter when flat on high."""
        if not config.FALLBACK or self._opened_this_cycle:
            return
        # as_time() accepts a datetime.time or "HH:MM". Comparing those raw raises TypeError.
        if as_time(self._clock_et(clock)) < as_time(config.FALLBACK_TIME):
            return
        flat = self._flat()
        first = self.risk.trades_today == 0 and flat
        reenter = config.REENTER_WHEN_FLAT and flat and self.risk.trades_today > 0
        if not (first or reenter):
            return
        self._take_best(signals, reduced=first)

    def _take_best(self, signals, reduced):
        held = {p["symbol"] for p in self.broker.positions() if abs(signed_qty(p)) > 0}
        tried = set()
        ordered = sorted(signals, key=lambda s: s["score"], reverse=True)
        # Learning re-orders by track record and skips clearly losing combos.
        # It never raises the size: shares_for and the risk checks are unchanged.
        ordered = learning.rank(ordered, "stocks")
        for sig in ordered:
            if sig["symbol"] in held or sig["symbol"] in tried:
                continue
            if learning.gate("stocks", sig.get("setup"), sig["symbol"])["status"] == "disabled":
                continue
            tried.add(sig["symbol"])
            factor = sig["size_factor"]
            if reduced:
                factor = min(factor, config.FALLBACK_SIZE_FACTOR)
            acct = self._account()
            qty = shares_for(sig["entry"], sig["stop"], acct, factor)
            if qty < 1:
                continue
            side = "buy" if sig["side"] == "long" else "sell"
            result = self.place_order({
                "symbol": sig["symbol"], "qty": qty, "side": side,
                "stop": sig["stop"], "target": sig["target"],
                "reason": f"fallback {sig['setup']} ({sig['quality']}): {sig['why']}",
            })
            if result.get("submitted"):
                log("fallback", symbol=sig["symbol"], side=side, qty=qty, setup=sig["setup"],
                    quality=sig["quality"])
                return
        log("declined", why="fallback found no order that passed risk")

    # ---- one agent cycle ------------------------------------------------
    def cycle(self, clock):
        self._cycle_now = clock.get("_now_dt") or clock.get("now")
        # Earnings dates are fetched in the background, once per symbol per day.
        event_blackout.warm_earnings_cache(self._cycle_now)
        acct = self._account()
        if self.risk.check_daily_loss(acct):
            log("halted", why=self.risk.halted_reason)
            self._flatten_equities("daily loss limit")
            return

        self._manage_or_break_trails()
        self._opened_this_cycle = False
        self._last_decline = ""
        snap, news, stops, signals = self._context(acct)
        history = "\n".join(f"- {s}" for s in self.recent[-5:]) or "- (first cycle today)"
        ranked = market.format_signals(signals[:12])
        learned = learning.prompt_block("stocks")
        learned = f"{learned}\n\n" if learned else ""
        researched = research.prompt_block("stocks", self._cycle_now)
        researched = f"{researched}\n\n" if researched else ""
        user_msg = (
            f"Time: {clock['now']}. Market closes {clock['next_close']}.\n"
            f"New opens today: {self.risk.trades_today}/{config.MAX_TRADES_PER_DAY}.\n"
            f"Your recent cycles:\n{history}\n\nYour notes from last cycle:\n{self.notes}\n\n"
            f"Stops recorded this session:\n{stops}\n\n"
            f"Watchlist snapshot (all {len(config.WATCHLIST)} symbols, one batched pull):\n{snap}\n\n"
            f"{learned}"
            f"{researched}"
            f"Ranked signals, best first. Take the top one you are not already in:\n{ranked}\n\n"
            f"Headlines:\n{news}\n\n"
            "Default is yes. Place the order, or decline with the risk rule that blocks every signal."
        )
        messages = [{"role": "user", "content": user_msg}]
        log("cycle_start", equity=acct["equity"], day_pnl=round(acct["day_pnl"], 2),
            symbols=len(config.WATCHLIST), signals=len(signals))

        try:
            self._converse(clock, messages)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log("error", error=str(e))
        if not self._opened_this_cycle:
            log("declined", why=self._last_decline or "no reason given")
        self._maybe_fallback(clock, signals)

    def _converse(self, clock, messages):
        for _ in range(config.MAX_TOOL_STEPS):
            resp = self.client.messages.create(model=config.MODEL, max_tokens=config.MAX_OUTPUT_TOKENS,
                                               system=SYSTEM_PROMPT, tools=TOOLS, messages=messages)
            messages.append({"role": "assistant", "content": resp.content})
            results, done = [], False
            for block in resp.content:
                if block.type == "text" and block.text.strip():
                    log("thought", text=block.text.strip())
                elif block.type == "tool_use":
                    if block.name == "finish_cycle":
                        self.notes = block.input.get("notes", self.notes)
                        self._last_decline = (block.input.get("declined") or "").strip()
                        self.recent.append(f"{clock['now'][11:16]} {block.input.get('summary', '')}")
                        log("summary", summary=block.input.get("summary", ""), notes=self.notes,
                            declined=self._last_decline)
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
        now = _as_dt(clock.get("_now_dt") or clock["now"])
        self.risk.new_day(now.date())
        if not clock["is_open"]:
            if self.recent:
                self.recent, self.notes = [], "No open plans yet."
            log("waiting", next_open=clock["next_open"])
            return 300
        close = _as_dt(clock.get("_next_close_dt") or clock["next_close"])
        to_close = close - now
        if to_close <= timedelta(minutes=config.FLATTEN_MINUTES_BEFORE_CLOSE):
            self._flatten_equities("end of day")
            self._setup_summary()
            return 60
        self.cycle(clock)
        self._setup_summary()
        return config.CYCLE_MINUTES * 60

    def _setup_summary(self):
        try:
            from setup_pnl import log_summary_if_due
            log_summary_if_due()
        except Exception:
            return

    def _track_flatten(self, positions, why):
        try:
            from setup_pnl import track_flatten
            track_flatten(positions, why)
        except Exception:
            return

    def _flatten_equities(self, why):
        """Close US equities only. Crypto trades through the stock close and a stock halt.

        Test doubles that only implement close_all still flatten the whole book.
        """
        self._trail_plans.clear()
        try:
            before = [p for p in (self.broker.positions() or []) if not config.is_crypto_position(p)]
        except Exception:
            before = []
        closer = getattr(self.broker, "close_equities", None)
        if closer is not None:
            closed = closer() or []
            if closed:
                log("flatten", why=why, symbols=list(closed))
            self._track_flatten(before, why)
            return
        if self.broker.positions():
            self.broker.close_all()
            log("flatten", why=why)
            self._track_flatten(before, why)

    def run(self):
        log("start", mode="LIVE" if config.LIVE else "PAPER", model=config.MODEL,
            aggression=config.AGGRESSION, watchlist=config.WATCHLIST)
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
    if not (config.ALPACA_KEY and config.ALPACA_SECRET and llm.api_key_for()):
        raise SystemExit("Missing keys. Copy .env.example to .env and fill it in (see README).")
    if config.LIVE:
        print("!!! LIVE TRADING WITH REAL MONEY. Ctrl+C now if that's not what you want. !!!")
        time.sleep(10)
    try:
        Trader().run()
    except KeyboardInterrupt:
        print("\nStopped. Open positions are left as they are; close them in the dashboard or Alpaca.")
