"""Hard guardrails. Every order the agent wants goes through check_order() first.
The agent never talks to the broker directly, so it can't skip these."""
import config


class RiskManager:
    def __init__(self):
        self.trades_today = 0
        self.day = None
        self.halted_reason = None

    def new_day(self, date):
        if date != self.day:
            self.day, self.trades_today, self.halted_reason = date, 0, None

    def check_daily_loss(self, account):
        if account["day_pnl_pct"] <= -config.DAILY_LOSS_LIMIT_PCT:
            self.halted_reason = (f"Daily loss limit hit ({account['day_pnl_pct']:.2f}% "
                                  f"<= -{config.DAILY_LOSS_LIMIT_PCT}%). Done for today.")
        return self.halted_reason

    def check_order(self, symbol, qty, side, price, account, positions):
        """Return None if allowed, or a reason string if blocked."""
        if self.halted_reason:
            return self.halted_reason
        if symbol not in config.WATCHLIST:
            return f"{symbol} is not on the watchlist."
        if qty <= 0 or qty != int(qty):
            return "Quantity must be a positive whole number."
        if self.trades_today >= config.MAX_TRADES_PER_DAY:
            return f"Max {config.MAX_TRADES_PER_DAY} trades per day reached."

        held = {p["symbol"]: p for p in positions}
        if side == "sell":
            have = held.get(symbol, {}).get("qty", 0)
            if qty > have:
                return f"Can only sell shares you hold (you hold {have:g}). No short selling."
            return None

        # buys
        if symbol not in held and len(held) >= config.MAX_OPEN_POSITIONS:
            return f"Already at max {config.MAX_OPEN_POSITIONS} open positions."
        existing = held.get(symbol, {}).get("market_value", 0)
        new_value = existing + qty * price
        cap = account["equity"] * config.MAX_POSITION_PCT / 100
        if new_value > cap:
            return (f"Position would be ${new_value:,.0f}, over the {config.MAX_POSITION_PCT}% "
                    f"cap of ${cap:,.0f}. Max additional shares: {int((cap - existing) // price)}.")
        if qty * price > account["buying_power"]:
            return "Not enough buying power."
        return None

    def record_trade(self):
        self.trades_today += 1
