"""End-of-day and daily-loss exits flatten shorts, and a short entry carries a stop."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from agent import SYSTEM_PROMPT, Trader
from broker import Broker, build_order_request, build_stop_request
from alpaca.trading.enums import OrderClass, OrderSide, PositionIntent

ETB = {"shortable": True, "easy_to_borrow": True, "marginable": True, "tradable": True}


def clock(now, close, open_=True):
    return {"is_open": open_, "now": now.isoformat(), "next_close": close.isoformat(),
            "next_open": now.isoformat(), "_now_dt": now, "_next_close_dt": close}


class FakeBroker:
    def __init__(self, positions):
        self._positions = positions
        self.closed = False
        self.events = []
        self.account_state = {
            "equity": 100_000, "buying_power": 200_000, "day_pnl": 0.0, "day_pnl_pct": 0.0,
            "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
            "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
        }

    def positions(self):
        return list(self._positions)

    def close_all(self):
        self.closed = True
        self.events.append("close_all")
        self._positions = []

    def account(self):
        return dict(self.account_state)

    def quote(self, symbol):
        return {"symbol": symbol, "bid": 100.0, "ask": 100.1}

    def asset_info(self, symbol):
        return dict(ETB)

    def market_order(self, symbol, qty, side, stop=None, intent="open"):
        self.events.append(("market", symbol, qty, side, stop, intent))
        return {"order_id": "1", "status": "accepted"}

    def cancel_open_orders(self, symbol):
        self.events.append(("cancel", symbol))

    def close_position(self, symbol):
        self.events.append(("close", symbol))

    def stop_order(self, symbol, qty, side, stop):
        self.events.append(("stop", symbol, qty, side, stop))
        return {"order_id": "2", "status": "accepted"}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch("agent.log"),
            patch("config.WATCHLIST", ["SPY", "QQQ", "AAPL"]),
            patch("config.MAX_POSITION_PCT", 10),
            patch("config.MAX_OPEN_POSITIONS", 4),
            patch("config.MAX_TRADES_PER_DAY", 20),
            patch("config.DAILY_LOSS_LIMIT_PCT", 2),
            patch("config.PDT_MIN_EQUITY", 25_000),
            patch("config.FLATTEN_MINUTES_BEFORE_CLOSE", 10),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_end_of_day_flatten_covers_a_short(self):
        broker = FakeBroker([{"symbol": "SPY", "qty": -10, "side": "short", "market_value": -1000}])
        trader = Trader(broker=broker, client=object())
        trader.cycle = lambda clock: (_ for _ in ()).throw(AssertionError("cycle should not run"))
        now = datetime(2026, 12, 10, 20, 55, tzinfo=timezone.utc)  # 15:55 ET
        close = now + timedelta(minutes=5)  # 16:00 ET
        delay = trader.step(clock(now, close))
        self.assertTrue(broker.closed)
        self.assertEqual(broker.events, ["close_all"])
        self.assertEqual(delay, 60)

    def test_flatten_does_nothing_when_flat(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 20, 55, tzinfo=timezone.utc)
        delay = trader.step(clock(now, now + timedelta(minutes=5)))
        self.assertFalse(broker.closed)
        self.assertEqual(delay, 60)

    def test_midday_does_not_flatten(self):
        broker = FakeBroker([{"symbol": "AAPL", "qty": -3, "side": "short"}])
        trader = Trader(broker=broker, client=object())
        trader.cycled = False
        trader.cycle = lambda clock: setattr(trader, "cycled", True)
        now = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)  # 14:00 ET
        trader.step(clock(now, now + timedelta(hours=2)))
        self.assertFalse(broker.closed)
        self.assertTrue(trader.cycled)

    def test_daily_loss_flattens_shorts(self):
        broker = FakeBroker([{"symbol": "NVDA", "qty": -4, "side": "short", "market_value": -800}])
        broker.account_state["day_pnl_pct"] = -2.4
        broker.account_state["day_pnl"] = -2400
        trader = Trader(broker=broker, client=object())
        trader.cycle({"now": "2026-12-10T15:00:00+00:00", "next_close": "2026-12-10T16:00:00+00:00"})
        self.assertTrue(broker.closed)
        self.assertEqual(broker.events, ["close_all"])

    def test_short_entry_submits_the_stop(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        out = trader.place_order({
            "symbol": "spy", "qty": 10, "side": "sell", "stop": 101, "target": 97,
            "reason": "opening-range breakdown",
        })
        self.assertTrue(out["submitted"])
        self.assertEqual(out["intent"], "open")
        self.assertEqual(broker.events, [("market", "SPY", 10, "sell", 101, "open")])
        self.assertEqual(trader.risk.stops["SPY"], 101.0)
        self.assertEqual(trader.risk.trades_today, 1)

    def test_cover_cancels_the_stop_and_closes(self):
        broker = FakeBroker([{"symbol": "SPY", "qty": -10, "side": "short",
                              "market_value": -1000, "price": 100}])
        trader = Trader(broker=broker, client=object())
        trader.risk.record_stop("SPY", 105)
        out = trader.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "reason": "target"})
        self.assertTrue(out["submitted"])
        self.assertEqual(out["intent"], "close")
        self.assertEqual(broker.events, [("cancel", "SPY"), ("close", "SPY")])
        self.assertNotIn("SPY", trader.risk.stops)
        self.assertEqual(trader.risk.trades_today, 0)

    def test_partial_cover_rearms_the_stop(self):
        broker = FakeBroker([{"symbol": "SPY", "qty": -10, "side": "short",
                              "market_value": -1000, "price": 100}])
        trader = Trader(broker=broker, client=object())
        trader.risk.record_stop("SPY", 105)
        trader.place_order({"symbol": "SPY", "qty": 4, "side": "buy", "reason": "scale out"})
        self.assertEqual(broker.events, [
            ("cancel", "SPY"),
            ("market", "SPY", 4, "buy", None, "close"),
            ("stop", "SPY", 6, "buy", 105),
        ])

    def test_short_without_stop_is_blocked_before_the_broker(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        out = trader.place_order({"symbol": "SPY", "qty": 10, "side": "sell", "reason": "no stop"})
        self.assertIn("blocked", out)
        self.assertEqual(broker.events, [])

    def test_instructions_describe_both_directions(self):
        self.assertNotIn("Long only", SYSTEM_PROMPT)
        self.assertNotIn("usually the right one", SYSTEM_PROMPT)
        for phrase in ("breakdown", "continuation", "Failed-breakout", "VWAP reclaim", "Mean reversion"):
            self.assertIn(phrase, SYSTEM_PROMPT)

    def test_close_all_cancels_orders_then_liquidates(self):
        broker = Broker.__new__(Broker)
        seen = {}

        class Trading:
            def close_all_positions(self, cancel_orders=None):
                seen["cancel_orders"] = cancel_orders

        broker.trading = Trading()
        broker.close_all()
        self.assertTrue(seen["cancel_orders"])

    def test_order_builders_attach_short_stops(self):
        opened = build_order_request("SPY", 10, "sell", stop=110.126, intent="open")
        self.assertEqual(opened.side, OrderSide.SELL)
        self.assertEqual(opened.order_class, OrderClass.OTO)
        self.assertEqual(opened.position_intent, PositionIntent.SELL_TO_OPEN)
        self.assertEqual(opened.stop_loss.stop_price, 110.13)

        cover = build_order_request("SPY", 10, "buy", intent="close")
        self.assertNotEqual(cover.order_class, OrderClass.OTO)
        self.assertEqual(cover.position_intent, PositionIntent.BUY_TO_CLOSE)
        self.assertIsNone(cover.stop_loss)

        stop = build_stop_request("SPY", 6, "buy", 110)
        self.assertEqual(stop.side, OrderSide.BUY)
        self.assertEqual(stop.stop_price, 110)
        self.assertEqual(stop.position_intent, PositionIntent.BUY_TO_CLOSE)


if __name__ == "__main__":
    unittest.main()
