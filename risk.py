"""Hard guardrails. Every order the agent wants goes through check_order() first.
The agent never talks to the broker directly, so it can't skip these.

Longs and shorts share the same size, exposure, trade-count, and daily-loss limits.
Opening a short also needs a stop above the market, an easy-to-borrow symbol, and a
margin account that can actually short.
"""
from decimal import Decimal, ROUND_HALF_UP

import config


def _cents(value):
    """Nearest cent as an int, so stop checks don't depend on binary floats."""
    return int((Decimal(str(value)) / Decimal("0.01")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def signed_qty(pos):
    """Share count for a position dict. Negative means short.

    Alpaca reports `side` separately and `qty` is not always signed, so the side wins.
    """
    if not pos:
        return 0.0
    qty = float(pos.get("qty") or 0)
    side = str(pos.get("side") or "").lower()
    if side == "short":
        return -abs(qty)
    if side == "long":
        return abs(qty)
    return qty


def position_notional(pos):
    """Absolute dollar exposure of one position."""
    if not pos:
        return 0.0
    if pos.get("market_value") is not None:
        return abs(float(pos["market_value"]))
    return abs(signed_qty(pos)) * float(pos.get("price") or 0)


def usable_buying_power(account):
    """Cash buying power, or the larger day-trade buying power when the account is margin."""
    cash_bp = float(account.get("buying_power") or 0)
    try:
        multiplier = float(account.get("multiplier") or 1)
    except (TypeError, ValueError):
        multiplier = 1
    if multiplier < 2:
        return cash_bp
    day_bp = float(account.get("daytrading_buying_power") or 0)
    return max(cash_bp, day_bp)


def shares_for(price, stop, account, size_factor=1.0):
    """Whole shares that fit the name cap, buying power, and what's left of the daily loss room."""
    try:
        price = float(price)
        stop = float(stop)
        factor = float(size_factor)
    except (TypeError, ValueError):
        return 0
    if price <= 0 or factor <= 0:
        return 0
    notional = float(account.get("equity") or 0) * config.MAX_POSITION_PCT / 100 * factor
    qty = int(notional // price)
    qty = min(qty, int(usable_buying_power(account) // price))
    risk_per_share = abs(price - stop)
    if risk_per_share <= 0:
        return 0
    start = float(account.get("equity") or 0) - float(account.get("day_pnl") or 0)
    room = start * config.DAILY_LOSS_LIMIT_PCT / 100 + float(account.get("day_pnl") or 0)
    qty = min(qty, int(max(room, 0) // risk_per_share))
    return max(qty, 0)


def order_intent(side, held, qty):
    """'open' (new risk), 'close' (reduce risk), or 'flip' (cross through flat)."""
    qty = float(qty)
    if side == "sell":
        if held > 0:
            return "close" if qty <= held + 1e-9 else "flip"
        return "open"  # flat or already short: open / add to the short
    if held < 0:
        return "close" if qty <= abs(held) + 1e-9 else "flip"
    return "open"


class RiskManager:
    def __init__(self):
        self.trades_today = 0
        self.day = None
        self.halted_reason = None
        self.stops = {}  # symbol -> stop price recorded for entries this session

    def new_day(self, date):
        if date != self.day:
            # Day stops expire overnight, and so does the halt. Same-day calls keep both.
            self.day, self.trades_today, self.halted_reason, self.stops = date, 0, None, {}

    def check_daily_loss(self, account):
        if account["day_pnl_pct"] <= -config.DAILY_LOSS_LIMIT_PCT:
            self.halted_reason = (f"Daily loss limit hit ({account['day_pnl_pct']:.2f}% "
                                  f"<= -{config.DAILY_LOSS_LIMIT_PCT}%). Done for today.")
        return self.halted_reason

    def record_stop(self, symbol, stop):
        self.stops[symbol.upper()] = round(float(stop), 2)

    def clear_stop(self, symbol):
        self.stops.pop(symbol.upper(), None)

    def check_order(self, symbol, qty, side, price, account, positions, stop=None, asset=None):
        """Return None if allowed, or a reason string if blocked.

        `asset` is the Alpaca asset dict (shortable, easy_to_borrow, marginable). It is
        only consulted when the order would open or add to a short.
        """
        if self.halted_reason:
            return self.halted_reason
        if account.get("trading_blocked") or account.get("account_blocked"):
            return "Account is blocked from trading."
        if symbol not in config.WATCHLIST:
            return f"{symbol} is not on the watchlist."
        if isinstance(qty, bool) or not isinstance(qty, (int, float)) or qty <= 0 or qty != int(qty):
            return "Quantity must be a positive whole number."
        if side not in ("buy", "sell"):
            return "Side must be buy or sell."
        if price is None or price <= 0:
            return "No usable price for this order."
        qty = int(qty)

        held_pos = next((p for p in positions if p.get("symbol") == symbol), None)
        held = signed_qty(held_pos)
        intent = order_intent(side, held, qty)
        if intent == "flip":
            direction = "long" if held > 0 else "short"
            return (f"That would flip {symbol} from {direction} to the other side. "
                    "Close it first, then open the new side on a later cycle.")
        # Covers and long exits reduce risk, so the trade cap and entry checks don't apply.
        # End-of-day and daily-loss exits go through close_all and never get here.
        if intent == "close":
            return None
        if self.trades_today >= config.MAX_TRADES_PER_DAY:
            return f"Max {config.MAX_TRADES_PER_DAY} trades per day reached."

        pdt = self._pdt_block(account)
        if pdt:
            return pdt

        opening_short = side == "sell"
        if opening_short:
            blocked = self._short_block(symbol, account, asset)
            if blocked:
                return blocked

        held_symbols = {p["symbol"] for p in positions if abs(signed_qty(p)) > 0}
        if symbol not in held_symbols and len(held_symbols) >= config.MAX_OPEN_POSITIONS:
            return f"Already at max {config.MAX_OPEN_POSITIONS} open positions."

        existing = position_notional(held_pos)
        new_value = existing + qty * price
        cap = account["equity"] * config.MAX_POSITION_PCT / 100
        if new_value > cap + 1e-6:
            room = int((cap - existing) // price) if price else 0
            return (f"Position would be ${new_value:,.0f}, over the {config.MAX_POSITION_PCT:g}% "
                    f"cap of ${cap:,.0f}. Max additional shares: {max(room, 0)}.")
        if qty * price > usable_buying_power(account) + 1e-6:
            return "Not enough buying power."

        gross = sum(position_notional(p) for p in positions) + qty * price
        gross_cap = account["equity"] * config.MAX_GROSS_EXPOSURE_PCT / 100
        if gross > gross_cap + 1e-6:
            return (f"Gross exposure would be ${gross:,.0f}, over the "
                    f"{config.MAX_GROSS_EXPOSURE_PCT:g}% cap of ${gross_cap:,.0f}.")
        return self._check_stop(side, price, qty, stop, account)

    def _pdt_block(self, account):
        """Block a new day trade when the account can't legally take one.

        Applies to longs and shorts. Closing an existing position is not checked here.
        """
        # PDT is a rule on the real Alpaca account, not on a virtual book.
        equity = float(account.get("alpaca_equity", account.get("equity")) or 0)
        if equity >= config.PDT_MIN_EQUITY:
            return None
        if account.get("pattern_day_trader"):
            return ("Account is under $25,000 and flagged as a pattern day trader. "
                    "New day trades are blocked; closing a position is still allowed.")
        if int(account.get("daytrade_count") or 0) >= 3:
            return ("Account is under $25,000 and already has 3 day trades in the window. "
                    "New opens are blocked; closing a position is still allowed.")
        return None

    def _short_block(self, symbol, account, asset):
        multiplier = account.get("multiplier") or 1
        try:
            multiplier = float(multiplier)
        except (TypeError, ValueError):
            multiplier = 1
        if not account.get("shorting_enabled", False):
            return "This account is not enabled for shorting."
        if multiplier < 2:
            return "Shorting needs a margin account (buying-power multiplier of at least 2)."
        if not asset or asset.get("error"):
            return f"Couldn't confirm {symbol} is shortable and easy to borrow."
        if not asset.get("shortable"):
            return f"{symbol} is not shortable."
        if not asset.get("easy_to_borrow"):
            return f"{symbol} is not easy to borrow. Hard-to-borrow names are blocked."
        if not asset.get("marginable", False):
            return f"{symbol} is not marginable, so it can't be shorted."
        return None

    def _check_stop(self, side, price, qty, stop, account):
        """Stops are required on every new long and every new short, on the correct side.

        Alpaca rejects a bracket stop that is not at least one cent beyond the
        expected fill (ask for a buy, bid for a sell). Dollar risk if the stop
        fills has to fit in what's left of the daily loss budget, measured from
        the start-of-day equity the same way the daily halt is.
        """
        if stop is None or stop == "":
            return ("A stop price is required when opening or adding. "
                    "Long stops go below entry; short stops go above.")
        try:
            stop_cents = _cents(stop)
            price_cents = _cents(price)
        except (ArithmeticError, TypeError, ValueError):
            return "Stop price must be a number."
        stop = stop_cents / 100
        price = price_cents / 100
        if side == "buy" and stop_cents > price_cents - 1:
            return (f"Long stop must be below the entry ({price:.2f}) by at least 0.01; "
                    f"got {stop:.2f}.")
        if side == "sell" and stop_cents < price_cents + 1:
            return (f"Short stop must be above the entry ({price:.2f}) by at least 0.01; "
                    f"got {stop:.2f}.")
        start = float(account["equity"]) - float(account.get("day_pnl") or 0)
        room = start * config.DAILY_LOSS_LIMIT_PCT / 100 + float(account.get("day_pnl") or 0)
        risk = abs(price - stop) * qty
        if risk > max(room, 0) + 1e-6:
            return (f"Risk to stop is ${risk:,.0f}, over the remaining daily loss "
                    f"room of ${max(room, 0):,.0f}.")
        return None

    def record_trade(self):
        self.trades_today += 1
