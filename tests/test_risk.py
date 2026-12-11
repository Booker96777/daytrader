"""Shorts use the same size and loss limits as longs, plus borrow and margin checks."""
import unittest
from unittest.mock import patch

from risk import RiskManager, order_intent, position_notional, shares_for, signed_qty

ETB = {"shortable": True, "easy_to_borrow": True, "marginable": True, "tradable": True}


def account(**overrides):
    base = {
        "equity": 100_000, "buying_power": 200_000, "day_pnl": 0.0, "day_pnl_pct": 0.0,
        "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
        "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
    }
    base.update(overrides)
    return base


def long_pos(symbol, qty, price):
    return {"symbol": symbol, "qty": qty, "side": "long",
            "market_value": qty * price, "price": price}


def short_pos(symbol, qty, price, signed=True):
    """`signed=False` mimics an Alpaca payload that reports a positive qty plus side=short."""
    q = -qty if signed else qty
    return {"symbol": symbol, "qty": q, "side": "short",
            "market_value": -qty * price, "price": price}


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch("config.WATCHLIST", ["SPY", "QQQ", "AAPL", "NVDA"]),
            patch("config.MAX_POSITION_PCT", 10),
            patch("config.MAX_OPEN_POSITIONS", 4),
            patch("config.MAX_TRADES_PER_DAY", 20),
            patch("config.DAILY_LOSS_LIMIT_PCT", 2),
            patch("config.MAX_GROSS_EXPOSURE_PCT", 40),
            patch("config.PDT_MIN_EQUITY", 25_000),
        ]
        for p in self.patches:
            p.start()
        self.risk = RiskManager()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def order(self, symbol, qty, side, price, positions=None, stop=None, asset=ETB, **acct):
        return self.risk.check_order(
            symbol, qty, side, price, account(**acct), positions or [], stop=stop, asset=asset)

    def test_signed_qty_trusts_the_side_flag(self):
        self.assertEqual(signed_qty(short_pos("SPY", 10, 100, signed=False)), -10)
        self.assertEqual(signed_qty(long_pos("SPY", 10, 100)), 10)
        self.assertEqual(position_notional(short_pos("SPY", 10, 100)), 1000)

    def test_short_open_allowed_with_stop_and_borrow(self):
        self.assertIsNone(self.order("SPY", 50, "sell", 100, stop=101))
        self.assertEqual(order_intent("sell", 0, 50), "open")

    def test_short_rejected_without_a_stop(self):
        reason = self.order("SPY", 10, "sell", 100)
        self.assertIn("stop", reason.lower())

    def test_short_stop_must_be_above_entry(self):
        reason = self.order("SPY", 10, "sell", 100, stop=99)
        self.assertIn("above", reason)

    def test_long_stop_must_be_below_entry(self):
        self.assertIsNone(self.order("SPY", 10, "buy", 100, stop=99))
        reason = self.order("SPY", 10, "buy", 100, stop=101)
        self.assertIn("below", reason)
        self.assertIn("stop", self.order("SPY", 10, "buy", 100).lower())

    def test_stop_must_clear_the_live_price_by_a_penny(self):
        self.assertIsNone(self.order("SPY", 10, "buy", 100, stop=99.99))
        self.assertIn("below", self.order("SPY", 10, "buy", 100, stop=100))
        self.assertIsNone(self.order("SPY", 10, "sell", 100, stop=100.01))
        self.assertIn("above", self.order("SPY", 10, "sell", 100, stop=100))

    def test_stop_string_is_accepted(self):
        self.assertIsNone(self.order("AAPL", 10, "sell", 100, stop="101.25"))

    def test_risk_to_stop_uses_the_daily_loss_budget(self):
        # 100 shares, $30 of room to the stop = $3,000, over the $2,000 daily budget.
        wide = self.order("SPY", 100, "sell", 50, stop=80)
        self.assertIn("Risk to stop", wide)
        self.assertIsNone(self.order("SPY", 100, "sell", 50, stop=60))
        # Same dollar check on a long.
        self.assertIn("Risk to stop", self.order("SPY", 100, "buy", 50, stop=20))
        self.assertIsNone(self.order("SPY", 100, "buy", 50, stop=40))

    def test_remaining_room_shrinks_after_a_loss(self):
        # Start-of-day equity 100k, already down $1,000, so $1,000 of room is left.
        blocked = self.order("SPY", 100, "sell", 50, stop=70, equity=99_000, day_pnl=-1000)
        self.assertIn("Risk to stop", blocked)
        self.assertIsNone(self.order("SPY", 50, "sell", 50, stop=60, equity=99_000, day_pnl=-1000))

    def test_position_cap_is_absolute_notional(self):
        self.assertIn("over the 10%", self.order("NVDA", 101, "sell", 100, stop=101))
        self.assertIsNone(self.order("NVDA", 100, "sell", 100, stop=101))

    def test_adding_to_a_short_respects_the_same_cap(self):
        held = [short_pos("NVDA", 50, 100)]
        self.assertIsNone(self.order("NVDA", 40, "sell", 100, held, stop=101))
        self.assertIn("over the 10%", self.order("NVDA", 60, "sell", 100, held, stop=101))

    def test_buying_power_blocks_a_short(self):
        self.assertEqual(self.order("SPY", 10, "sell", 100, stop=101, buying_power=500),
                         "Not enough buying power.")

    def test_margin_buying_power_is_used_when_the_account_allows(self):
        # 50 shares at $100 is $5,000. Cash buying power is only $1,000; day-trade BP covers it.
        self.assertIsNone(self.order(
            "SPY", 50, "buy", 100, stop=99, buying_power=1000,
            daytrading_buying_power=20000, multiplier=4))
        self.assertEqual(self.order(
            "SPY", 50, "buy", 100, stop=99, buying_power=1000,
            daytrading_buying_power=20000, multiplier=1), "Not enough buying power.")

    def test_shares_for_shrinks_to_the_stop_and_the_size_factor(self):
        acct = account()
        self.assertEqual(shares_for(100, 99, acct, 1), 100)       # 10% of 100k, risk fits
        self.assertEqual(shares_for(100, 99, acct, 0.5), 50)      # half size
        self.assertEqual(shares_for(100, 50, acct, 1), 40)        # $50 of risk, $2,000 room
        self.assertEqual(shares_for(100, 100, acct, 1), 0)

    def test_max_positions_counts_shorts(self):
        # Four open shorts fill the book. Adding to one of them is still allowed.
        held = [short_pos(s, 1, 100) for s in ("SPY", "QQQ", "AAPL", "NVDA")]
        self.assertIsNone(self.order("SPY", 1, "sell", 100, held, stop=101))

    def test_new_name_blocked_at_max_positions(self):
        # Patch a wider watchlist just for this call by including the symbol via the module.
        with patch("config.WATCHLIST", ["SPY", "QQQ", "AAPL", "NVDA", "IWM"]):
            held = [long_pos(s, 1, 50) for s in ("SPY", "QQQ", "AAPL", "NVDA")]
            reason = self.order("IWM", 1, "sell", 50, held, stop=51)
        self.assertIn("max 4 open positions", reason)

    def test_gross_exposure_caps_the_book(self):
        held = [long_pos(s, 150, 100) for s in ("SPY", "QQQ", "AAPL")]  # 15k each, drifted
        with patch("config.WATCHLIST", ["SPY", "QQQ", "AAPL", "NVDA"]):
            reason = self.order("NVDA", 1, "sell", 100, held, stop=101)
        self.assertIn("Gross exposure", reason)
        # 10k x 3 = 30k, plus a 5k short, stays inside the 40k gross cap.
        held = [short_pos(s, 100, 100) for s in ("SPY", "QQQ", "AAPL")]
        self.assertIsNone(self.order("NVDA", 50, "sell", 100, held, stop=101))

    def test_not_shortable_or_hard_to_borrow(self):
        self.assertIn("not shortable", self.order(
            "SPY", 10, "sell", 100, stop=101, asset={"shortable": False, "easy_to_borrow": True, "marginable": True}))
        self.assertIn("easy to borrow", self.order(
            "SPY", 10, "sell", 100, stop=101, asset={"shortable": True, "easy_to_borrow": False, "marginable": True}))
        self.assertIn("not marginable", self.order(
            "SPY", 10, "sell", 100, stop=101, asset={"shortable": True, "easy_to_borrow": True, "marginable": False}))
        self.assertIn("Couldn't confirm", self.order("SPY", 10, "sell", 100, stop=101, asset=None))
        self.assertIn("Couldn't confirm", self.order(
            "SPY", 10, "sell", 100, stop=101, asset={"error": "down"}))

    def test_account_must_be_allowed_to_short(self):
        self.assertIn("not enabled", self.order("SPY", 10, "sell", 100, stop=101, shorting_enabled=False))
        self.assertIn("margin", self.order("SPY", 10, "sell", 100, stop=101, multiplier=1))
        self.assertIsNone(self.order("SPY", 10, "sell", 100, stop=101, multiplier=2))
        self.assertIsNone(self.order("SPY", 10, "sell", 100, stop=101, multiplier="4"))

    def test_pdt_blocks_new_opens_in_both_directions_not_exits(self):
        small = dict(equity=10_000, daytrade_count=3)
        self.assertIn("3 day trades", self.order("SPY", 1, "sell", 100, stop=101, **small))
        self.assertIn("3 day trades", self.order("SPY", 1, "buy", 100, stop=99, **small))
        cover = self.order("SPY", 5, "buy", 100, [short_pos("SPY", 5, 100)], **small)
        self.assertIsNone(cover)
        self.assertIn("pattern day trader", self.order(
            "SPY", 1, "sell", 100, stop=101, equity=10_000, pattern_day_trader=True))
        # At or above $25k the day-trade count doesn't block.
        self.assertIsNone(self.order(
            "SPY", 10, "sell", 100, stop=101, equity=25_000, daytrade_count=4))

    def test_cover_and_long_exit_do_not_need_a_stop(self):
        self.assertIsNone(self.order("SPY", 10, "buy", 100, [short_pos("SPY", 10, 100)]))
        self.assertIsNone(self.order("SPY", 4, "buy", 90, [short_pos("SPY", 10, 100, signed=False)]))
        self.assertIsNone(self.order("AAPL", 10, "sell", 100, [long_pos("AAPL", 10, 100)]))
        self.assertIsNone(self.order("AAPL", 3, "sell", 100, [long_pos("AAPL", 10, 100)]))

    def test_flip_is_blocked(self):
        self.assertIn("flip", self.order("SPY", 15, "sell", 100, [long_pos("SPY", 10, 100)]))
        self.assertIn("flip", self.order("SPY", 15, "buy", 100, [short_pos("SPY", 10, 100)]))

    def test_daily_halt_and_trade_cap(self):
        self.risk.check_daily_loss({"day_pnl_pct": -2.5})
        self.assertIn("Daily loss", self.order("SPY", 1, "sell", 100, stop=101))
        self.risk.halted_reason = None
        self.risk.trades_today = 20
        self.assertIn("Max 20", self.order("SPY", 1, "sell", 100, stop=101))
        # A cover is still allowed once the open-trade cap is used up.
        self.assertIsNone(self.order("SPY", 5, "buy", 100, [short_pos("SPY", 5, 100)]))

    def test_watchlist_quantity_and_blocked_account(self):
        self.assertIn("not on the watchlist", self.order("META", 1, "buy", 100, stop=99))
        self.assertIn("whole number", self.order("SPY", 1.5, "buy", 100, stop=99))
        self.assertIn("whole number", self.order("SPY", 0, "sell", 100, stop=101))
        self.assertIn("whole number", self.order("SPY", -5, "sell", 100, stop=101))
        self.assertEqual(self.order("SPY", 1, "sell", 0, stop=101), "No usable price for this order.")
        self.assertIn("blocked", self.order("SPY", 1, "buy", 100, stop=99, trading_blocked=True).lower())

    def test_recorded_stop_clears(self):
        from datetime import date
        self.risk.record_stop("spy", 101.2)
        self.assertEqual(self.risk.stops["SPY"], 101.2)
        self.risk.clear_stop("SPY")
        self.assertNotIn("SPY", self.risk.stops)
        self.risk.record_stop("SPY", 110)
        self.risk.check_daily_loss({"day_pnl_pct": -3})
        self.risk.trades_today = 4
        self.risk.new_day(date(2026, 12, 11))
        self.assertEqual(self.risk.stops, {})
        self.assertIsNone(self.risk.halted_reason)
        self.assertEqual(self.risk.trades_today, 0)
        self.risk.record_stop("SPY", 111)
        self.risk.new_day(date(2026, 12, 11))
        self.assertEqual(self.risk.stops["SPY"], 111)


if __name__ == "__main__":
    unittest.main()
