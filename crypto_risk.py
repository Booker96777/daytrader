"""Risk limits for the 24/7 crypto book.

The numbers match the stock aggression profile (25% / 8 names / 150% gross /
30 opens / 5% daily loss on high) but they apply to crypto positions only.
Crypto is long-only, fractional, and not subject to the pattern-day-trader rule.
The daily loss is the crypto book's own P&L over the current ET calendar day,
including nights and weekends, not Alpaca's equity-session day P&L.
"""
import json
import os
from datetime import date

from decimal import Decimal, ROUND_DOWN

import config
from config import is_crypto_position, normalize_crypto_symbol


def _decimal_places(increment):
    text = f"{Decimal(str(increment)).normalize():f}"
    if "." not in text:
        return 0
    return len(text.split(".", 1)[1])


def quantize_qty(qty, increment):
    """Floor `qty` to the asset's trade increment. Returns a float the API can accept."""
    try:
        qty = Decimal(str(qty))
    except Exception:
        return 0.0
    if qty <= 0:
        return 0.0
    if increment is None or float(increment) <= 0:
        inc = Decimal("0.00000001")
    else:
        inc = Decimal(str(increment))
    if inc <= 0:
        return 0.0
    steps = (qty / inc).to_integral_value(rounding=ROUND_DOWN)
    out = steps * inc
    if out <= 0:
        return 0.0
    return round(float(out), _decimal_places(inc))


def crypto_qty_for(price, stop, account, size_factor=1.0, rules=None, day_pnl=0.0):
    """Fractional qty that fits the name cap, buying power, min size, and loss room.

    Same envelope as shares_for, without the whole-share floor. A result below
    Alpaca's min qty or min notional is 0 so the caller skips the order.
    """
    rules = rules or {}
    try:
        price = float(price)
        stop = float(stop)
        factor = float(size_factor)
    except (TypeError, ValueError):
        return 0.0
    if price <= 0 or factor <= 0:
        return 0.0
    equity = float(account.get("equity") or 0)
    notional = equity * config.CRYPTO_MAX_POSITION_PCT / 100 * factor
    buying_power = float(account.get("buying_power") or 0)
    qty = notional / price
    if buying_power > 0:
        qty = min(qty, buying_power / price)
    risk_per_unit = abs(price - stop)
    if risk_per_unit <= 0:
        return 0.0
    room = equity * config.CRYPTO_DAILY_LOSS_LIMIT_PCT / 100 + float(day_pnl or 0)
    if room <= 0:
        return 0.0
    qty = min(qty, room / risk_per_unit)
    increment = rules.get("min_trade_increment")
    qty = quantize_qty(qty, increment)
    min_qty = float(rules.get("min_order_size") or 0)
    min_notional = float(rules.get("min_notional") or config.CRYPTO_MIN_NOTIONAL or 0)
    if qty <= 0:
        return 0.0
    if min_qty and qty + 1e-12 < min_qty:
        return 0.0
    if min_notional and qty * price + 1e-9 < min_notional:
        return 0.0
    return qty


def _held_qty(pos):
    if not pos:
        return 0.0
    qty = abs(float(pos.get("qty") or 0))
    side = str(pos.get("side") or "").lower()
    if side == "short" or float(pos.get("qty") or 0) < 0:
        return 0.0
    return qty


class CryptoRisk:
    def __init__(self, state_path=None):
        self.state_path = state_path
        self.day = None
        self.trades_today = 0
        self.realized_today = 0.0
        self.basis = {}  # symbol -> unrealized P&L at the ET day boundary
        self.halted_reason = None
        self.plans = {}  # symbol -> stop / target / entry / peak
        self.paused = False
        if state_path:
            self.load()

    def new_day(self, day, positions):
        """Roll the ET date. Open plans stay; the loss counter and halt do not.

        Positions that were already open are baselined at their current
        unrealized P&L so only movement after the roll counts toward the halt.
        """
        if isinstance(day, str):
            day = date.fromisoformat(day)
        if day == self.day:
            return False
        self.day = day
        self.trades_today = 0
        self.realized_today = 0.0
        self.halted_reason = None
        self.basis = {}
        for pos in positions or []:
            if not is_crypto_position(pos):
                continue
            sym = normalize_crypto_symbol(pos.get("symbol"))
            self.basis[sym] = float(pos.get("unrealized_pnl") or 0)
        return True

    def day_pnl(self, positions):
        """Crypto P&L since the ET day boundary. Stock positions are ignored."""
        pnl = float(self.realized_today)
        for pos in positions or []:
            if not is_crypto_position(pos):
                continue
            sym = normalize_crypto_symbol(pos.get("symbol"))
            pnl += float(pos.get("unrealized_pnl") or 0) - float(self.basis.get(sym, 0) or 0)
        return pnl

    def check_daily_loss(self, positions, equity):
        """Halt new crypto opens when the crypto book is through its own daily limit."""
        equity = float(equity or 0)
        pnl = self.day_pnl(positions)
        pct = (pnl / equity * 100) if equity else 0.0
        limit = config.CRYPTO_DAILY_LOSS_LIMIT_PCT
        if pct <= -limit:
            self.halted_reason = (
                f"Crypto daily loss limit hit ({pct:.2f}% <= -{limit:g}%). "
                "Done until the next ET day.")
        return self.halted_reason, pnl, pct

    def record_open(self, symbol, plan):
        sym = normalize_crypto_symbol(symbol)
        self.plans[sym] = dict(plan)
        self.basis.setdefault(sym, 0.0)
        self.trades_today += 1

    def record_close(self, symbol, realized_pnl):
        """Count only the piece of P&L earned after the ET day boundary."""
        sym = normalize_crypto_symbol(symbol)
        basis = float(self.basis.pop(sym, 0.0) or 0.0)
        self.realized_today += float(realized_pnl) - basis
        self.plans.pop(sym, None)

    def clear_plans(self):
        self.plans = {}

    def check_order(self, symbol, qty, side, price, account, positions, stop=None, rules=None,
                    day_pnl=None):
        """Return None if allowed, or a reason string. Closes skip the open caps.

        Pattern-day-trader checks are intentionally absent. Shorts are always rejected.
        """
        rules = rules or {}
        symbol = normalize_crypto_symbol(symbol)
        if symbol not in config.CRYPTO_WATCHLIST:
            return f"{symbol} is not on the crypto watchlist."
        if side not in ("buy", "sell"):
            return "Side must be buy or sell."
        if isinstance(qty, bool):
            return "Quantity must be a positive number."
        try:
            qty = float(qty)
            price = float(price)
        except (TypeError, ValueError):
            return "Quantity must be a positive number."
        if qty <= 0:
            return "Quantity must be a positive number."
        if price <= 0:
            return "No usable price for this order."
        if rules.get("tradable") is False:
            return f"{symbol} is not tradable on Alpaca."

        crypto_positions = [p for p in positions or [] if is_crypto_position(p)]
        held_pos = next(
            (p for p in crypto_positions if normalize_crypto_symbol(p.get("symbol")) == symbol),
            None)
        held = _held_qty(held_pos)

        if side == "sell":
            if held <= 0:
                return "Crypto is long-only. Alpaca does not support shorting crypto."
            if qty > held + 1e-8:
                return (f"That would short {symbol}. Sell only up to the open long "
                        f"({held:g}).")
            return None

        if self.halted_reason:
            return self.halted_reason
        if account.get("trading_blocked") or account.get("account_blocked"):
            return "Account is blocked from trading."
        if self.trades_today >= config.CRYPTO_MAX_TRADES_PER_DAY:
            return f"Max {config.CRYPTO_MAX_TRADES_PER_DAY} crypto trades per day reached."

        increment = rules.get("min_trade_increment")
        if increment and abs((qty / float(increment)) - round(qty / float(increment))) > 1e-4:
            return f"Quantity {qty:g} is not a multiple of the {increment:g} trade increment."
        min_qty = float(rules.get("min_order_size") or 0)
        if min_qty and qty + 1e-12 < min_qty:
            return f"Quantity {qty:g} is below the minimum order size of {min_qty:g}."
        min_notional = float(rules.get("min_notional") or config.CRYPTO_MIN_NOTIONAL or 0)
        if min_notional and qty * price + 1e-9 < min_notional:
            return (f"Order notional ${qty * price:,.2f} is below Alpaca's "
                    f"${min_notional:g} crypto minimum.")

        held_symbols = {normalize_crypto_symbol(p.get("symbol")) for p in crypto_positions if _held_qty(p) > 0}
        if symbol not in held_symbols and len(held_symbols) >= config.CRYPTO_MAX_OPEN_POSITIONS:
            return f"Already at max {config.CRYPTO_MAX_OPEN_POSITIONS} open crypto positions."

        existing = abs(float(held_pos.get("market_value") or 0)) if held_pos else held * price
        new_value = existing + qty * price
        cap = float(account["equity"]) * config.CRYPTO_MAX_POSITION_PCT / 100
        if new_value > cap + 1e-6:
            return (f"Position would be ${new_value:,.0f}, over the "
                    f"{config.CRYPTO_MAX_POSITION_PCT:g}% cap of ${cap:,.0f}.")
        if qty * price > float(account.get("buying_power") or 0) + 1e-6:
            return "Not enough buying power."

        gross = sum(abs(float(p.get("market_value") or 0)) for p in crypto_positions) + qty * price
        gross_cap = float(account["equity"]) * config.CRYPTO_MAX_GROSS_EXPOSURE_PCT / 100
        if gross > gross_cap + 1e-6:
            return (f"Crypto gross exposure would be ${gross:,.0f}, over the "
                    f"{config.CRYPTO_MAX_GROSS_EXPOSURE_PCT:g}% cap of ${gross_cap:,.0f}.")
        return self._check_stop(price, qty, stop, account, day_pnl)

    def _check_stop(self, price, qty, stop, account, day_pnl=None):
        if stop is None or stop == "":
            return "A stop price is required when opening a crypto long. Stops go below entry."
        try:
            stop = float(stop)
        except (TypeError, ValueError):
            return "Stop price must be a number."
        if not stop < price:
            return f"Long stop must be below the entry ({price:.8g}); got {stop:.8g}."
        equity = float(account.get("equity") or 0)
        # Room is the crypto book's remaining daily budget. Stock day P&L is a
        # different book and is not subtracted here.
        if day_pnl is None:
            day_pnl = self.realized_today
        room = equity * config.CRYPTO_DAILY_LOSS_LIMIT_PCT / 100 + float(day_pnl)
        risk = abs(price - stop) * qty
        if risk > max(room, 0) + 1e-4:
            return (f"Risk to stop is ${risk:,.2f}, over the remaining crypto daily loss "
                    f"room of ${max(room, 0):,.2f}.")
        return None

    def snapshot(self):
        return {
            "day": self.day.isoformat() if self.day else None,
            "trades_today": self.trades_today,
            "realized_today": self.realized_today,
            "halted_reason": self.halted_reason,
            "paused": self.paused,
            "plans": self.plans,
        }

    def save(self):
        if not self.state_path:
            return
        payload = {
            "day": self.day.isoformat() if self.day else None,
            "trades_today": self.trades_today,
            "realized_today": self.realized_today,
            "basis": self.basis,
            "halted_reason": self.halted_reason,
            "paused": self.paused,
            "plans": self.plans,
        }
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, self.state_path)

    def load(self):
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path) as f:
                payload = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        raw_day = payload.get("day")
        self.day = date.fromisoformat(raw_day) if raw_day else None
        self.trades_today = int(payload.get("trades_today") or 0)
        self.realized_today = float(payload.get("realized_today") or 0)
        self.basis = {normalize_crypto_symbol(k): float(v) for k, v in (payload.get("basis") or {}).items()}
        self.halted_reason = payload.get("halted_reason")
        self.paused = bool(payload.get("paused"))
        self.plans = payload.get("plans") or {}
