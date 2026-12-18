"""24/7 crypto engine. Runs on its own loop, next to the equity agent, and never
waits for the US cash session or flattens at 15:50 ET.

Alpaca crypto is long-only and has no bracket, OCO, stop-market, or trailing-stop
orders. Stops and targets are checked every cycle against the latest quote, on
a 1-minute clock by default, while signals are scored on higher-timeframe bars.
A GTC stop-limit rests at the broker as a backstop for the gap between cycles.
Closing a pair cancels open orders first so the close is not rejected for
held_for_orders.

Entries are full setups only. A flat book does not force a buy, and a stop-out
starts a per-symbol cooldown. The engine does not call the model. Signals are
scored locally, which keeps Anthropic traffic on the equity loop only.
"""
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import config
import crypto_market
import learning
import research
import virtual_books
from clocks import as_datetime
from config import is_crypto_position, normalize_crypto_symbol
from crypto_risk import CryptoRisk, cash_known, crypto_qty_for, quantize_qty, spendable_usd

_ET = ZoneInfo("America/New_York")
_MISSED = {"canceled", "cancelled", "expired", "rejected", "suspended"}


def _crypto_positions(positions):
    return [p for p in positions or [] if is_crypto_position(p)]


def _bid(quote, pos):
    if quote and quote.get("bid"):
        return float(quote["bid"])
    if pos and pos.get("price"):
        return float(pos["price"])
    if quote and quote.get("ask"):
        return float(quote["ask"])
    return None


def order_filled(result):
    """IOC market orders fill or die immediately. A zero-fill cancel is a miss."""
    if not result:
        return False
    status = str(result.get("status") or "").lower()
    filled = float(result.get("filled_qty") or 0)
    if filled > 0:
        return True
    if status in _MISSED:
        return False
    return True


def insufficient_usd(exc):
    """True when Alpaca rejected the order for USD cash, not for a bad quantity."""
    text = str(exc).lower()
    return ("insufficient balance" in text or "insufficient buying power" in text
            or "insufficient usd" in text)


class CryptoTrader:
    def __init__(self, broker, risk=None, books=None):
        self.broker = broker
        # Crypto virtual paper book. None (test doubles, or VIRTUAL_BOOKS_ENABLED=0)
        # keeps the old whole-account sizing.
        self.books = books if books is not None else virtual_books.books_for(broker)
        path = None if risk is not None else config.CRYPTO_STATE_FILE
        self.risk = risk if risk is not None else CryptoRisk(state_path=path)
        self.paused = bool(self.risk.paused)
        self.last = {"at": None, "signals": 0, "opened": 0, "exits": 0, "note": "not started"}
        self.day_pnl = 0.0
        self.day_pnl_pct = 0.0
        self._account_log_at = None
        self._account_log_cash = None

    # ---- one cycle ------------------------------------------------------
    def step(self, now=None):
        """One 24/7 pass. Returns seconds until the next pass.

        `now` is only for tests. The live loop does not consult the equity clock,
        so a closed stock market and the 15:50 flatten do not apply.
        """
        now = as_datetime(now or datetime.now(timezone.utc))
        self.cycle(now)
        minutes = max(int(config.CRYPTO_CYCLE_MINUTES or 1), 1)
        return minutes * 60

    def cycle(self, now=None):
        from agent import log

        now = as_datetime(now or datetime.now(timezone.utc))
        all_positions = self.broker.positions() or []
        positions = _crypto_positions(all_positions)
        # Date is the ET calendar day. UTC midnight is still the previous
        # evening in New York, and the open counter must not reset then.
        self.risk.new_day(now.astimezone(_ET).date(), all_positions)
        self.paused = bool(self.paused or self.risk.paused)
        account = self.broker.account() or {}
        equity = float(account.get("equity") or 0)
        # Sizing, caps, cash, and the loss limit use the Crypto book's own money.
        # The fee-inclusive attribution still reads the real account equity.
        scoped = self._scoped_account(account, all_positions, now)
        basis = scoped.get("start_of_day_equity") if scoped.get("book") == "crypto" else None
        halted, pnl, pct = self.risk.check_daily_loss(
            positions, equity, all_positions, basis_equity=basis)
        self.day_pnl, self.day_pnl_pct = pnl, pct
        self._log_account(now, account, all_positions, scoped)
        if halted:
            log("crypto_halt", why=halted, day_pnl=round(pnl, 2),
                equity=round(equity, 2),
                equity_anchor=self.risk.pnl_detail.get("anchor"),
                mark_pnl=round(float(self.risk.pnl_detail.get("mark") or 0), 2),
                equity_pnl=round(float(self.risk.pnl_detail.get("attributed") or 0), 2))
            if positions:
                self.flatten(why="crypto daily loss", now=now)
            self._remember(now, 0, 0, 0, halted)
            self.risk.save()
            return

        try:
            rows = self.broker.crypto_watchlist_snapshot(config.CRYPTO_WATCHLIST, now=now)
        except Exception as exc:
            log("crypto_error", error=f"snapshot failed: {exc}")
            rows = []
        quotes = {row["symbol"]: {"bid": row.get("bid"), "ask": row.get("ask")} for row in rows}

        exits = self._enforce_exits(positions, quotes, now)
        positions = _crypto_positions(self.broker.positions())
        opened = 0
        if self.paused:
            note = "paused; managing stops only"
        elif not rows and not positions:
            note = "no crypto data this cycle"
        else:
            opened, note = self._enter(rows, positions, scoped, now)
            positions = _crypto_positions(self.broker.positions())
        self._sync_protection(positions, quotes)
        self._remember(now, len(crypto_market.rank_signals(rows)), opened, exits, note)
        self.risk.save()

    def _scoped_account(self, account, positions, now=None):
        books = getattr(self, "books", None)
        if books is None:
            return account
        try:
            books.refresh(self.broker, account=account, positions=positions, now=now)
            return books.scope_account("crypto", account, positions, now)
        except Exception as exc:
            from agent import log
            log("crypto_error", error=f"crypto book unavailable, using the whole account: {exc}")
            return account

    def _log_account(self, now, account, positions, scoped=None):
        """Equity, cash, and P&L. Every few minutes, and when cash moves.

        Mark-to-market ticks every cycle. Logging those would bury the file.
        Cash changes when a fill lands, which is the line worth seeing sooner.
        """
        from agent import log

        def money(value):
            return round(float(value or 0), 2)

        crypto_positions = _crypto_positions(positions)
        equity_positions = [p for p in positions or [] if not is_crypto_position(p)]
        detail = self.risk.pnl_detail or {}
        snap = {
            "equity": money(account.get("equity")),
            "cash": money(account.get("cash")),
            "buying_power": money(account.get("buying_power")),
            "day_pnl": money(account.get("day_pnl")),
            "day_pnl_pct": round(float(account.get("day_pnl_pct") or 0), 4),
            # Halt figure: worse of mark-to-market and fee-inclusive equity change.
            "crypto_day_pnl": money(self.day_pnl),
            "crypto_day_pnl_pct": round(float(self.day_pnl_pct or 0), 4),
            "crypto_mark_pnl": money(detail.get("mark")),
            "crypto_equity_pnl": money(detail.get("attributed")),
            "equity_anchor": money(detail.get("anchor")),
            "account_equity_change": money(detail.get("equity_change")),
            "stock_day_pnl": money(detail.get("stock_pnl")),
            "crypto_unrealized": money(sum(float(p.get("unrealized_pnl") or 0) for p in crypto_positions)),
            "equity_unrealized": money(sum(float(p.get("unrealized_pnl") or 0) for p in equity_positions)),
        }
        raw_cash = account.get("non_marginable_buying_power")
        if raw_cash is not None and raw_cash != "":
            snap["non_marginable_buying_power"] = money(raw_cash)
        if scoped is not None and scoped.get("book") == "crypto":
            snap["book_equity"] = money(scoped.get("equity"))
            snap["book_cash"] = money(scoped.get("cash"))
            snap["book_day_pnl"] = money(scoped.get("day_pnl"))
        try:
            interval = int(config.CRYPTO_ACCOUNT_LOG_MINUTES)
        except (TypeError, ValueError):
            interval = 5
        if interval < 0:
            interval = 0
        last = self._account_log_at
        elapsed = None if last is None else (now - last).total_seconds()
        due = last is None or interval <= 0 or elapsed >= interval * 60
        cash_moved = (self._account_log_cash is None
                      or abs(snap["cash"] - self._account_log_cash) >= 0.01)
        if not due and not (cash_moved and elapsed is not None and elapsed >= 60):
            return
        self._account_log_at = now
        self._account_log_cash = snap["cash"]
        log("crypto_account", **snap)
        try:
            from setup_pnl import log_summary_if_due
            log_summary_if_due(now)
        except Exception:
            pass

    def _remember(self, now, signals, opened, exits, note):
        self.last = {
            "at": now.isoformat(timespec="seconds"),
            "signals": signals,
            "opened": opened,
            "exits": exits,
            "note": note,
        }

    def _track_crypto_open(self, symbol, sig, qty, price):
        """Remember the setup. Failure here does not change the fill."""
        try:
            from setup_pnl import note_open
            note_open(
                symbol=symbol, asset_class="crypto", side="long", qty=qty, entry=price,
                stop=sig.get("stop"), target=sig.get("target"), setup=sig.get("setup"),
                reason=sig.get("why") or "", quality=sig.get("quality"))
        except Exception:
            return

    def _track_crypto_close(self, symbol, plan, entry, exit_px, qty, reason):
        """A moved stop is a trail. The broker order itself is unchanged."""
        try:
            from setup_pnl import note_close
            plan = plan or {}
            ledger_reason = reason
            try:
                initial = float(plan.get("initial_stop") or plan.get("stop") or 0)
                current = float(plan.get("stop") or 0)
            except (TypeError, ValueError):
                initial, current = 0.0, 0.0
            if reason == "stop" and current > initial + 1e-9:
                ledger_reason = "trail"
            note_close(
                symbol=symbol, asset_class="crypto", qty=qty, exit_price=exit_px,
                reason=ledger_reason, entry=entry,
                stop=plan.get("initial_stop") or plan.get("stop"),
                setup=plan.get("setup"), side="long")
        except Exception:
            return

    def _net_pnl(self, entry, exit_px, qty):
        """Price P&L minus the taker fee on the entry and the exit.

        Spread and extra slippage show up in the account equity change, which
        is what the daily halt uses. This number is the logged close.
        """
        qty = abs(float(qty or 0))
        gross = (float(exit_px) - float(entry)) * qty
        fee_pct = float(config.CRYPTO_TAKER_FEE_PCT or 0) / 100.0
        fees = fee_pct * (abs(float(entry)) + abs(float(exit_px))) * qty
        return gross - fees

    def _enforce_exits(self, positions, quotes, now):
        from agent import log

        exits = 0
        for pos in positions:
            sym = normalize_crypto_symbol(pos.get("symbol"))
            plan = self.risk.plans.get(sym)
            price = _bid(quotes.get(sym), pos)
            if price is None:
                continue
            if plan is None:
                plan = self._adopt(pos, price)
            # Trail off the bid we can actually sell. A stale mark above the bid
            # would ratchet the stop through the market and flatten immediately.
            crypto_market.ratchet_stop(plan, price)
            reason = None
            if price >= float(plan["target"]):
                reason = "target"
            elif price <= float(plan["stop"]):
                reason = "stop"
            if reason is None:
                if float(plan["stop"]) > float(plan.get("initial_stop") or plan["stop"]) + 1e-12:
                    moved = float(plan["stop"])
                    if abs(moved - float(plan.get("logged_stop") or 0)) / moved > 0.001:
                        plan["logged_stop"] = moved
                        log("crypto_trail", symbol=sym, stop=moved, peak=plan.get("peak"))
                continue
            exit_px = price
            entry = float(pos.get("avg_entry") or plan.get("entry") or exit_px)
            qty = abs(float(pos.get("qty") or 0))
            try:
                self.broker.close_crypto_position(sym)
            except Exception as exc:
                log("crypto_error", error=f"{sym} {reason} close failed: {exc}")
                continue
            realized = self._net_pnl(entry, exit_px, qty)
            self.risk.record_close(sym, realized, now=now)
            kind = "crypto_target" if reason == "target" else "crypto_stop"
            log(kind, symbol=sym, qty=qty, price=exit_px, stop=plan.get("initial_stop"),
                target=plan.get("target"), pnl=round(realized, 2))
            self._track_crypto_close(sym, plan, entry, exit_px, qty, reason)
            exits += 1
        return exits

    def _adopt(self, pos, price):
        """A position with no plan (restart, or a fill we didn't record) gets a stop.

        The stop uses the same floor as a new entry. The target stays above
        the current price so a restart does not immediately flatten a winner.
        """
        entry = float(pos.get("avg_entry") or price)
        floor_pct = float(config.CRYPTO_MIN_STOP_PCT or 1.5) / 100
        cap_pct = float(config.CRYPTO_MAX_STOP_PCT or floor_pct * 100) / 100
        if cap_pct < floor_pct:
            cap_pct = floor_pct
        risk = entry * floor_pct
        stop = crypto_market.round_price(min(entry, price) - risk)
        if stop is None or stop >= price:
            stop = crypto_market.round_price(price * (1 - floor_pct))
        if stop is not None and entry > 0 and (entry - stop) / entry > cap_pct * 1.02:
            stop = crypto_market.round_price(min(entry, price) * (1 - cap_pct))
        target_r = max(float(config.CRYPTO_TARGET_R or 2.5), float(config.CRYPTO_MIN_REWARD_RISK or 2))
        risk_px = max(entry - float(stop or 0), entry * floor_pct)
        target = entry + target_r * risk_px
        if price >= target:
            target = price + target_r * risk_px
        target = crypto_market.round_price(target)
        plan = {
            "entry": entry, "stop": stop, "initial_stop": stop,
            "initial_risk": max(entry - float(stop or entry), entry * floor_pct),
            "target": target, "peak": max(entry, price),
            "qty": abs(float(pos.get("qty") or 0)),
            "resting_stop": None, "adopted": True,
        }
        self.risk.plans[normalize_crypto_symbol(pos.get("symbol"))] = plan
        return plan

    def _enter(self, rows, positions, account, now):
        from agent import log

        held = {normalize_crypto_symbol(p.get("symbol")) for p in positions}
        signals = crypto_market.rank_signals(rows)
        if not signals:
            return 0, "no ranked signal"
        # Working setups first; clearly losing ones are paused or probed small.
        signals = learning.rank(signals, "crypto", now)
        opened = 0
        cap = max(int(config.CRYPTO_ENTRIES_PER_CYCLE or 1), 1)
        blocked = []
        # The broker may not show a fill until the next poll. Track it locally so
        # this cycle can't open the same name twice or blow through the gross cap.
        # `reserved` is USD already committed to buys submitted earlier in this
        # cycle, including ones Alpaca has not reflected in cash yet.
        book = list(positions)
        account = dict(account)
        reserved = 0.0
        min_notional = float(config.CRYPTO_MIN_NOTIONAL or 0)
        for sig in signals:
            if opened >= cap:
                break
            sym = sig["symbol"]
            if sym in held:
                continue
            if sig.get("side") != "long":
                continue
            # Near-misses and the old flat-book fallback are not trades.
            # Only a clean full setup can open.
            if sig.get("quality") != "full":
                blocked.append(f"{sym} skipped ({sig.get('quality') or 'unranked'} setup)")
                continue
            # Research hook: macro blackouts and the avoid list block NEW
            # entries only; exits above are never gated by research.
            why = research.crypto_entry_block(sym, now)
            if why:
                blocked.append(f"{sym}: {why}")
                log("crypto_blocked", symbol=sym, qty=0, side="buy", why=why)
                continue
            learned = learning.gate("crypto", sig.get("setup"), sym, now)
            if learned["status"] == "disabled":
                blocked.append(f"{sym} {sig.get('setup')} paused by learning ({learned['reason']})")
                continue
            rules = self._rules(sym)
            # The learned multiplier is clamped to [0, 1]: it can only shrink the
            # size crypto_qty_for allows, never raise it.
            factor = float(sig.get("size_factor") or 1) * learning.clamp_factor(learned["factor"])
            # Fractional Kelly, applied after the learning gates. Also clamped to
            # [0, 1]; with KELLY_SIZING unset it is always 1 (no change).
            kelly = learning.kelly_factor("crypto", sig.get("setup"), learned["status"], now)
            if kelly <= 0:
                blocked.append(f"{sym} {sig.get('setup')} stood down by Kelly (no proven edge)")
                continue
            factor *= kelly
            # Research bias multiplier, clamped to [0, 1]: shrink-only.
            research_mult = research.crypto_size_mult(sym, now)
            factor *= research_mult
            day_pnl = self.risk.current_pnl(book)
            budget = spendable_usd(account, reserved)
            qty = crypto_qty_for(
                sig["entry"], sig["stop"], account, factor, rules,
                day_pnl=day_pnl, reserved_usd=reserved)
            if research_mult < 1.0:
                research.note_crypto_size(sym, None, qty, now)
            elif research.entry_decision("crypto", sym, "long", now).get("action") == "tagged":
                research.note_crypto_size(sym, qty, qty, now)
            if qty <= 0:
                floor = max(min_notional, float(rules.get("min_notional") or 0))
                if budget + 1e-9 < floor:
                    if cash_known(account):
                        why = f"Not enough USD cash (${budget:,.2f} available)."
                    else:
                        why = "Not enough buying power."
                    blocked.append(f"{sym}: {why}")
                    log("crypto_blocked", symbol=sym, qty=0, side="buy", why=why)
                    break
                blocked.append(f"{sym} size rounded to zero")
                continue
            reason = self.risk.check_order(
                sym, qty, "buy", sig["entry"], account, book,
                stop=sig["stop"], target=sig.get("target"), rules=rules,
                day_pnl=day_pnl, reserved_usd=reserved, now=now)
            if reason:
                blocked.append(f"{sym}: {reason}")
                log("crypto_blocked", symbol=sym, qty=qty, side="buy", why=reason)
                if cash_known(account) and reason.startswith("Not enough USD cash"):
                    break
                continue
            if self.paused or self.risk.halted_reason:
                break
            price = float(sig["entry"])
            requested = qty * price
            reserved += requested
            try:
                result = self.broker.crypto_market_order(sym, qty, "buy")
            except Exception as exc:
                reserved = max(0.0, reserved - requested)
                if insufficient_usd(exc):
                    detail = " ".join(str(exc).split())
                    if len(detail) > 180:
                        detail = detail[:177] + "..."
                    why = f"insufficient USD cash: {detail}"
                    blocked.append(f"{sym}: {why}")
                    log("crypto_blocked", symbol=sym, qty=qty, side="buy", why=why)
                    break
                log("crypto_error", error=f"{sym} buy {qty}: {exc}")
                blocked.append(f"{sym} order failed")
                continue
            if not order_filled(result):
                reserved = max(0.0, reserved - requested)
                blocked.append(f"{sym} not filled")
                continue
            filled = float(result.get("filled_qty") or 0) or qty
            plan = {
                "entry": price, "stop": float(sig["stop"]),
                "initial_stop": float(sig["stop"]),
                "initial_risk": max(price - float(sig["stop"]), 0),
                "target": float(sig["target"]), "peak": price,
                "qty": filled, "resting_stop": None,
                "setup": sig["setup"], "quality": sig["quality"],
            }
            self.risk.record_open(sym, plan)
            held.add(sym)
            opened += 1
            stop_pct = (price - float(sig["stop"])) / price * 100 if price else 0
            target_pct = (float(sig["target"]) - price) / price * 100 if price else 0
            log("crypto_trade", symbol=sym, qty=filled, side="buy", price=price,
                stop=sig["stop"], target=sig["target"],
                stop_pct=round(stop_pct, 3), target_pct=round(target_pct, 3),
                setup=sig["setup"], quality=sig["quality"], reason=sig["why"])
            self._track_crypto_open(sym, sig, filled, price)
            notional = filled * price
            reserved = max(0.0, reserved - requested + notional)
            book.append({
                "symbol": sym, "qty": filled, "side": "long", "asset_class": "crypto",
                "market_value": notional, "price": price, "avg_entry": price,
                "unrealized_pnl": 0,
            })
        if opened:
            return opened, f"opened {opened}"
        if blocked:
            why = "; ".join(blocked[:4])
            log("crypto_declined", why=why)
            return 0, why
        return 0, "no new name passed the book"

    def _rules(self, symbol):
        try:
            return self.broker.crypto_asset_rules(symbol)
        except Exception:
            return {"tradable": True, "min_notional": config.CRYPTO_MIN_NOTIONAL,
                    "min_order_size": None, "min_trade_increment": None,
                    "price_increment": None}

    def _sync_protection(self, positions, quotes):
        """Rest or replace the GTC stop-limit so a crash between cycles is still protected."""
        from agent import log

        for pos in positions:
            sym = normalize_crypto_symbol(pos.get("symbol"))
            plan = self.risk.plans.get(sym)
            if not plan:
                continue
            qty = abs(float(pos.get("qty") or plan.get("qty") or 0))
            rules = self._rules(sym)
            qty = quantize_qty(qty, rules.get("min_trade_increment"))
            if qty <= 0:
                continue
            stop, limit = crypto_market.stop_limit_prices(plan["stop"], rules.get("price_increment"))
            plan["stop"] = stop
            resting = plan.get("resting_stop")
            if resting is not None and abs(float(resting) - stop) <= max(stop * 0.0005, 1e-8):
                continue
            try:
                self.broker.cancel_crypto_orders(sym)
                self.broker.crypto_stop_limit(sym, qty, stop, limit)
            except Exception as exc:
                # The software stop still fires next cycle. Don't fail the loop.
                log("crypto_error", error=f"{sym} stop-limit not resting: {exc}")
                plan["resting_stop"] = None
                continue
            plan["resting_stop"] = stop

    def flatten(self, why="manual", now=None):
        from agent import log

        positions = _crypto_positions(self.broker.positions())
        for pos in positions:
            sym = normalize_crypto_symbol(pos.get("symbol"))
            try:
                self.broker.close_crypto_position(sym)
            except Exception as exc:
                log("crypto_error", error=f"{sym} flatten failed: {exc}")
                continue
            entry = float(pos.get("avg_entry") or 0)
            price = float(pos.get("price") or entry)
            qty = abs(float(pos.get("qty") or 0))
            plan = dict(self.risk.plans.get(sym) or {})
            self.risk.record_close(sym, self._net_pnl(entry, price, qty), now=now)
            self._track_crypto_close(sym, plan, entry, price, qty, why)
        self.risk.clear_plans()
        log("crypto_flatten", why=why, count=len(positions))
        self.risk.save()

    def pause(self, why="manual"):
        from agent import log

        self.paused = True
        self.risk.paused = True
        self.risk.save()
        log("crypto_paused", why=why)

    def resume(self):
        from agent import log

        self.paused = False
        self.risk.paused = False
        self.risk.save()
        log("crypto_resume", why="operator")

    def status(self):
        if not config.CRYPTO_ENABLED:
            state = "disabled"
        elif self.risk.halted_reason:
            state = "halted"
        elif self.paused:
            state = "paused"
        else:
            state = "running"
        return {
            "enabled": bool(config.CRYPTO_ENABLED),
            "running": state == "running",
            "status": state,
            "session": "24/7",
            "cycle_minutes": config.CRYPTO_CYCLE_MINUTES,
            "watchlist": list(config.CRYPTO_WATCHLIST),
            "trades_today": self.risk.trades_today,
            "max_trades": config.CRYPTO_MAX_TRADES_PER_DAY,
            "halted_reason": self.risk.halted_reason,
            "paused": self.paused,
            "day": self.risk.day.isoformat() if self.risk.day else None,
            "day_pnl": self.day_pnl,
            "day_pnl_pct": self.day_pnl_pct,
            "last": self.last,
            "plans": self.risk.plans,
            "limits": config.crypto_limits(),
        }

    def run(self, sleep=time.sleep):
        from agent import log

        if not config.CRYPTO_ENABLED:
            log("crypto_disabled", why="CRYPTO_ENABLED is off")
            return
        log("crypto_start", mode="LIVE" if config.LIVE else "PAPER",
            watchlist=config.CRYPTO_WATCHLIST, cycle_minutes=config.CRYPTO_CYCLE_MINUTES,
            aggression=config.AGGRESSION)
        while True:
            try:
                delay = self.step()
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                log("crypto_error", error=str(exc))
                delay = max(int(config.CRYPTO_CYCLE_MINUTES or 1), 1) * 60
            sleep(delay)


if __name__ == "__main__":
    from broker import Broker

    if not (config.ALPACA_KEY and config.ALPACA_SECRET):
        raise SystemExit("Missing Alpaca keys. Copy .env.example to .env and fill it in.")
    if not config.CRYPTO_ENABLED:
        raise SystemExit("CRYPTO_ENABLED is off.")
    try:
        CryptoTrader(Broker()).run()
    except KeyboardInterrupt:
        print("\nCrypto loop stopped. Open crypto positions are left as they are.")
