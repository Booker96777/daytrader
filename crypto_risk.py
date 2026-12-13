"""Risk limits for the 24/7 crypto book.

Size, concurrency, and the daily loss halt are crypto's own caps. They do
not follow the stock aggression profile. Crypto is long-only, fractional,
and not subject to the pattern-day-trader rule.

The daily loss is the worse of two numbers over the current ET day, nights
and weekends included:

* mark-to-market of crypto positions plus realized closes
* the change in account equity since the day's anchor, minus the stock
  book's own P&L

The equity figure is what catches taker fees and slippage. Mark-to-market
alone reported about -4% on the morning the account was actually down about
-13%. Alpaca's equity-session day P&L is not used.
"""
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN

import config
from clocks import ET as _ET
from clocks import as_datetime
from config import is_crypto_position, normalize_crypto_symbol

# Used when an asset lookup did not return a trade increment. Alpaca crypto
# increments are commonly 1e-8 or finer; flooring here still drops float dust.
_DEFAULT_INCREMENT = Decimal("0.00000001")
_CASH_KEYS = ("non_marginable_buying_power", "cash")


def _to_decimal(value):
    """Decimal from a number or numeric string. Floats use their shortest repr."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value).strip())
    except Exception:
        return None


def _increment_decimal(increment):
    inc = _to_decimal(increment)
    if inc is None or inc <= 0:
        return _DEFAULT_INCREMENT
    return inc


def _quantum(increment):
    """Smallest decimal place of `increment`, so format() does not add digits."""
    inc = _increment_decimal(increment).normalize()
    places = max(-inc.as_tuple().exponent, 0)
    return Decimal("1").scaleb(-places)


def quantize_qty_decimal(qty, increment=None):
    """Floor `qty` to a Decimal multiple of the trade increment."""
    q = _to_decimal(qty)
    if q is None or q <= 0:
        return Decimal("0")
    inc = _increment_decimal(increment)
    steps = (q / inc).to_integral_value(rounding=ROUND_DOWN)
    if steps <= 0:
        return Decimal("0")
    out = (steps * inc).quantize(_quantum(inc), rounding=ROUND_DOWN)
    if out <= 0:
        return Decimal("0")
    return out


def format_qty(qty, increment=None):
    """Fixed-point qty string with no exponent and no trailing float dust."""
    out = quantize_qty_decimal(qty, increment)
    if out <= 0:
        return "0"
    text = format(out, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def quantize_qty(qty, increment=None):
    """Floor `qty` to the asset's trade increment.

    The float is the shortest round-trip of that Decimal, so a later
    `Decimal(str(qty))` is still an exact multiple. Alpaca's order body should
    still send `format_qty` rather than the float.
    """
    text = format_qty(qty, increment)
    if text == "0":
        return 0.0
    return float(text)


def is_increment_multiple(qty, increment):
    """True when `qty` is an exact Decimal multiple of `increment`.

    Float division is not used. A qty such as 2200.414820568 against a 1e-9
    increment is exact in Decimal and inexact in binary, and the binary test
    rejects it.
    """
    if increment is None:
        return True
    inc = _to_decimal(increment)
    if inc is None or inc <= 0:
        return True
    q = _to_decimal(qty)
    if q is None or q <= 0:
        return False
    ratio = q / inc
    return ratio == ratio.to_integral_value()


def decimal_text(value):
    dec = _to_decimal(value)
    if dec is None:
        return str(value)
    text = format(dec, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _buffer_pct():
    try:
        pct = float(config.CRYPTO_CASH_BUFFER_PCT)
    except (TypeError, ValueError):
        return 0.0
    if pct <= 0:
        return 0.0
    if pct >= 100:
        return 100.0
    return pct


def _present_amount(account, key):
    if not account or key not in account:
        return None
    raw = account.get(key)
    if raw is None or raw == "":
        return None
    amount = _to_decimal(raw)
    if amount is None:
        return None
    if amount < 0:
        return Decimal("0")
    return amount


def cash_known(account):
    """True when the snapshot has a USD cash figure, not only margin buying power."""
    return any(_present_amount(account, key) is not None for key in _CASH_KEYS)


def spendable_usd(account, reserved=0.0):
    """USD that can back a crypto buy.

    Crypto is non-marginable, so cash and non-marginable buying power cap the
    order even when equity buying power is larger. `reserved` is notional
    already committed to buys earlier in this cycle. A small buffer
    (CRYPTO_CASH_BUFFER_PCT) is left for fees and slippage only when a cash
    figure is present. With buying power alone, the full figure is usable so
    equity-style sizing stays exact.
    """
    account = account or {}
    cash_like = [amount for key in _CASH_KEYS if (amount := _present_amount(account, key)) is not None]
    buying_power = _present_amount(account, "buying_power")
    if cash_like:
        raw = min(cash_like)
        if buying_power is not None:
            raw = min(raw, buying_power)
        buffered = True
    elif buying_power is not None:
        raw = buying_power
        buffered = False
    else:
        raw = Decimal("0")
        buffered = False
    hold = _to_decimal(reserved)
    if hold is not None and hold > 0:
        raw -= hold
    if raw <= 0:
        return 0.0
    if buffered:
        pct = _buffer_pct()
        if pct >= 100:
            return 0.0
        if pct > 0:
            raw *= (Decimal("1") - Decimal(str(pct)) / Decimal("100"))
    if raw <= 0:
        return 0.0
    return float(raw)


def _over_budget(qty, price, budget):
    if budget is None:
        return False
    qty_dec = _to_decimal(qty)
    price_dec = _to_decimal(price)
    cap = _to_decimal(budget)
    if qty_dec is None or price_dec is None or cap is None:
        return False
    return qty_dec * price_dec > cap + Decimal("0.000001")


def _fit_budget(qty, price, budget, increment):
    """Floor once more so Decimal(qty) * price cannot sit a hair over the cash."""
    if qty <= 0 or budget is None or not _over_budget(qty, price, budget):
        return qty
    qty = quantize_qty(_to_decimal(budget) / _to_decimal(price), increment)
    if qty > 0 and _over_budget(qty, price, budget):
        qty = quantize_qty(_to_decimal(qty) - _increment_decimal(increment), increment)
    if qty > 0 and _over_budget(qty, price, budget):
        return 0.0
    return qty


def _trading_day(day):
    """ET calendar date. Datetimes convert; a bare date is already that day.

    UTC midnight is still the previous ET date during Eastern evening, so a
    timezone-aware timestamp is converted before the date is taken. Naive
    timestamps are UTC, which is the clock the process runs on.
    """
    if isinstance(day, datetime):
        if day.tzinfo is None:
            day = day.replace(tzinfo=timezone.utc)
        return day.astimezone(_ET).date()
    if isinstance(day, date):
        return day
    if isinstance(day, str):
        text = day.strip()
        if len(text) <= 10:
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return _trading_day(parsed)
    raise TypeError(f"trading day must be a date or timestamp, got {type(day).__name__}")


def daily_trade_cap():
    """Positive cap, or 0 when crypto opens are unlimited (0 / None)."""
    cap = config.CRYPTO_MAX_TRADES_PER_DAY
    if cap is None:
        return 0
    try:
        cap = int(cap)
    except (TypeError, ValueError):
        return 0
    return cap if cap > 0 else 0


def crypto_qty_for(price, stop, account, size_factor=1.0, rules=None, day_pnl=0.0,
                   reserved_usd=0.0):
    """Fractional qty that fits the name cap, USD cash, min size, and loss room.

    Same envelope as shares_for, without the whole-share floor. A result below
    Alpaca's min qty or min notional is 0 so the caller skips the order.
    `reserved_usd` is notional already committed to buys in this cycle.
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
    budget = spendable_usd(account, reserved_usd)
    if budget <= 0:
        return 0.0
    qty = min(notional / price, budget / price)
    risk_per_unit = abs(price - stop)
    if risk_per_unit <= 0:
        return 0.0
    room = equity * config.CRYPTO_DAILY_LOSS_LIMIT_PCT / 100 + float(day_pnl or 0)
    if room <= 0:
        return 0.0
    qty = min(qty, room / risk_per_unit)
    increment = rules.get("min_trade_increment")
    qty = quantize_qty(qty, increment)
    qty = _fit_budget(qty, price, budget, increment)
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


def _stock_unrealized(positions):
    """Symbol -> unrealized P&L for non-crypto positions. Crypto is excluded."""
    out = {}
    for pos in positions or []:
        if is_crypto_position(pos):
            continue
        sym = str(pos.get("symbol") or "").upper()
        if not sym:
            continue
        out[sym] = float(pos.get("unrealized_pnl") or 0)
    return out


def _as_dt(value):
    if isinstance(value, datetime):
        return as_datetime(value)
    if isinstance(value, str) and value:
        return as_datetime(value)
    return None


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
        self.equity_anchor = None
        self.stock_basis = {}
        self.stock_realized = 0.0
        self._stock_last = {}
        self.cooldowns = {}  # symbol -> aware datetime
        self.pnl_detail = {}
        if state_path:
            self.load()

    def new_day(self, day, positions):
        """Roll the ET date. Open plans stay; the loss counter and halt do not.

        Positions that were already open are baselined at their current
        unrealized P&L so only movement after the roll counts toward the halt.
        The equity anchor is cleared so the next account snapshot starts the
        fee-inclusive counter. Per-symbol cooldowns keep their clock.
        """
        day = _trading_day(day)
        if day == self.day:
            return False
        self.day = day
        self.trades_today = 0
        self.realized_today = 0.0
        self.halted_reason = None
        self.basis = {}
        self.equity_anchor = None
        self.stock_basis = {}
        self.stock_realized = 0.0
        self._stock_last = {}
        self.pnl_detail = {}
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

    def note_equity(self, equity, positions):
        """Anchor account equity for the ET day and split off stock P&L.

        The first snapshot of the day (or the first one after a restart that
        has no anchor) records equity and the stock book's unrealized P&L.
        Later snapshots return the equity change minus the stock book's own
        change, which leaves crypto fills, fees, and slippage.
        """
        equity = float(equity or 0)
        stocks = _stock_unrealized(positions)
        if self.equity_anchor is None:
            self.equity_anchor = equity
            self.stock_basis = {sym: float(unreal) for sym, unreal in stocks.items()}
            self._stock_last = dict(self.stock_basis)
            self.pnl_detail = {
                "attributed": 0.0, "stock_pnl": 0.0, "equity_change": 0.0,
                "anchor": self.equity_anchor, "mark": None,
            }
            return self.pnl_detail
        if not self._stock_last and not self.stock_basis:
            self.stock_basis = {sym: float(unreal) for sym, unreal in stocks.items()}
            self._stock_last = dict(self.stock_basis)
        self._roll_closed_stocks(stocks)
        stock_pnl = float(self.stock_realized)
        for sym, unreal in stocks.items():
            stock_pnl += float(unreal) - float(self.stock_basis.get(sym, 0) or 0)
        equity_change = equity - float(self.equity_anchor)
        self.pnl_detail = {
            "attributed": equity_change - stock_pnl,
            "stock_pnl": stock_pnl,
            "equity_change": equity_change,
            "anchor": float(self.equity_anchor),
            "mark": self.pnl_detail.get("mark") if self.pnl_detail else None,
        }
        return self.pnl_detail

    def _roll_closed_stocks(self, stocks):
        """A stock that disappeared is booked at its last unrealized P&L."""
        for sym in list(self._stock_last):
            if sym in stocks:
                continue
            last_u = float(self._stock_last[sym])
            base = float(self.stock_basis.pop(sym, 0) or 0)
            self.stock_realized += last_u - base
        for sym in stocks:
            self.stock_basis.setdefault(sym, 0.0)
        self._stock_last = {sym: float(unreal) for sym, unreal in stocks.items()}

    def current_pnl(self, positions):
        """Worse of mark-to-market and the fee-inclusive equity change.

        Closes since the last equity snapshot move the mark. The equity
        number is shifted by that same amount so a stop-out this cycle
        shrinks the room before the next account pull.
        """
        mark = self.day_pnl(positions)
        detail = self.pnl_detail or {}
        if "attributed" not in detail or detail.get("anchor") is None:
            return mark
        anchor_mark = detail.get("mark")
        if anchor_mark is None:
            anchor_mark = mark
        attributed = float(detail["attributed"]) + (mark - float(anchor_mark))
        return min(mark, attributed)

    def check_daily_loss(self, positions, equity, all_positions=None, basis_equity=None):
        """Halt when real crypto P&L, fees included, is through the daily limit.

        `positions` is the crypto book (mark-to-market). `all_positions`
        includes stocks so their P&L is not charged to crypto. When the
        caller only has the crypto book, stock P&L is treated as flat.
        `basis_equity`, when given, is the Crypto virtual book's start-of-day
        equity, so the percent limit is measured against crypto's own money.
        """
        if all_positions is None:
            all_positions = positions
        mark = self.day_pnl(positions)
        detail = self.note_equity(equity, all_positions)
        detail["mark"] = mark
        self.pnl_detail = detail
        pnl = min(mark, float(detail["attributed"]))
        anchor = float(detail.get("anchor") or equity or 0)
        if basis_equity:
            anchor = float(basis_equity)
        pct = (pnl / anchor * 100) if anchor else 0.0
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
        self.cooldowns.pop(sym, None)
        self.trades_today += 1

    def record_close(self, symbol, realized_pnl, now=None):
        """Count only the piece of P&L earned after the ET day boundary.

        The close also starts the per-symbol cooldown so the next cycle
        cannot buy the same pair back.
        """
        sym = normalize_crypto_symbol(symbol)
        basis = float(self.basis.pop(sym, 0.0) or 0.0)
        self.realized_today += float(realized_pnl) - basis
        self.plans.pop(sym, None)
        self._start_cooldown(sym, now)

    def _start_cooldown(self, symbol, now=None):
        try:
            minutes = int(config.CRYPTO_COOLDOWN_MINUTES or 0)
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            return
        when = as_datetime(now or datetime.now(timezone.utc))
        self.cooldowns[symbol] = when + timedelta(minutes=minutes)

    def cooldown_reason(self, symbol, now=None):
        """None when the symbol may be bought. Otherwise a short reason."""
        sym = normalize_crypto_symbol(symbol)
        until = self.cooldowns.get(sym)
        if until is None:
            return None
        until = _as_dt(until)
        if until is None:
            self.cooldowns.pop(sym, None)
            return None
        self.cooldowns[sym] = until
        when = as_datetime(now or datetime.now(timezone.utc))
        if when >= until:
            self.cooldowns.pop(sym, None)
            return None
        remaining = int((until - when).total_seconds() // 60) + 1
        return f"{sym} is cooling down for {remaining} more minute(s) after an exit."

    def clear_plans(self):
        self.plans = {}

    def check_order(self, symbol, qty, side, price, account, positions, stop=None, rules=None,
                    day_pnl=None, reserved_usd=0.0, now=None, target=None):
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
        cooling = self.cooldown_reason(symbol, now)
        if cooling:
            return cooling
        if account.get("trading_blocked") or account.get("account_blocked"):
            return "Account is blocked from trading."
        cap = daily_trade_cap()
        if cap and self.trades_today >= cap:
            return f"Max {cap} crypto trades per day reached."

        increment = rules.get("min_trade_increment")
        if increment and not is_increment_multiple(qty, increment):
            return (f"Quantity {decimal_text(qty)} is not a multiple of the "
                    f"{decimal_text(increment)} trade increment.")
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
        budget = spendable_usd(account, reserved_usd)
        if qty * price > budget + 1e-6:
            if cash_known(account):
                return (f"Not enough USD cash (order ${qty * price:,.2f}, "
                        f"available ${budget:,.2f}).")
            return "Not enough buying power."

        gross = sum(abs(float(p.get("market_value") or 0)) for p in crypto_positions) + qty * price
        gross_cap = float(account["equity"]) * config.CRYPTO_MAX_GROSS_EXPOSURE_PCT / 100
        if gross > gross_cap + 1e-6:
            return (f"Crypto gross exposure would be ${gross:,.0f}, over the "
                    f"{config.CRYPTO_MAX_GROSS_EXPOSURE_PCT:g}% cap of ${gross_cap:,.0f}.")
        return self._check_stop(price, qty, stop, account, day_pnl, target=target)

    def _check_stop(self, price, qty, stop, account, day_pnl=None, target=None):
        if stop is None or stop == "":
            return "A stop price is required when opening a crypto long. Stops go below entry."
        try:
            stop = float(stop)
        except (TypeError, ValueError):
            return "Stop price must be a number."
        if not stop < price:
            return f"Long stop must be below the entry ({price:.8g}); got {stop:.8g}."
        dist_pct = (price - stop) / price * 100
        floor = float(config.CRYPTO_MIN_STOP_PCT or 0)
        ceiling = float(config.CRYPTO_MAX_STOP_PCT or 0)
        if floor > 0 and dist_pct + 1e-4 < floor:
            return (f"Stop is {dist_pct:.2f}% away, under the {floor:g}% minimum. "
                    "That is inside fees and the spread.")
        if ceiling > 0 and dist_pct > ceiling + 0.02:
            return f"Stop is {dist_pct:.2f}% away, over the {ceiling:g}% maximum."
        if target not in (None, ""):
            try:
                target = float(target)
            except (TypeError, ValueError):
                return "Target price must be a number."
            reward = target - price
            risk = price - stop
            min_rr = float(config.CRYPTO_MIN_REWARD_RISK or 0)
            if risk <= 0 or (min_rr and reward + 1e-9 < min_rr * risk):
                ratio = (reward / risk) if risk else 0
                return f"Target is {ratio:.2f}R, under the {min_rr:g}R minimum."
            min_target = max(
                float(config.CRYPTO_MIN_TARGET_PCT or 0), config.round_trip_cost_pct())
            reward_pct = reward / price * 100
            if min_target and reward_pct + 1e-4 < min_target:
                return (f"Target is {reward_pct:.2f}% away, under the {min_target:g}% "
                        "needed to clear round-trip fees and spread.")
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

    def _cooldown_dump(self):
        out = {}
        for sym, until in self.cooldowns.items():
            when = _as_dt(until)
            if when is not None:
                out[normalize_crypto_symbol(sym)] = when.isoformat()
        return out

    def snapshot(self):
        return {
            "day": self.day.isoformat() if self.day else None,
            "trades_today": self.trades_today,
            "realized_today": self.realized_today,
            "halted_reason": self.halted_reason,
            "paused": self.paused,
            "plans": self.plans,
            "equity_anchor": self.equity_anchor,
            "cooldowns": self._cooldown_dump(),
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
            "equity_anchor": self.equity_anchor,
            "stock_basis": self.stock_basis,
            "stock_realized": self.stock_realized,
            "stock_last": self._stock_last,
            "cooldowns": self._cooldown_dump(),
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
        anchor = payload.get("equity_anchor")
        self.equity_anchor = float(anchor) if anchor not in (None, "") else None
        self.stock_basis = {
            str(k).upper(): float(v) for k, v in (payload.get("stock_basis") or {}).items()}
        self.stock_realized = float(payload.get("stock_realized") or 0)
        self._stock_last = {
            str(k).upper(): float(v) for k, v in (payload.get("stock_last") or {}).items()}
        self.cooldowns = {}
        for sym, raw in (payload.get("cooldowns") or {}).items():
            when = _as_dt(raw)
            if when is not None:
                self.cooldowns[normalize_crypto_symbol(sym)] = when
