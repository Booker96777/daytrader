"""End-of-day and daily-loss exits flatten shorts, and a short entry carries a stop."""
import unittest
from datetime import datetime, time, timedelta, timezone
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
        self.rows = []
        self.unshortable = set()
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
        if symbol in self.unshortable:
            return {"shortable": False, "easy_to_borrow": False, "marginable": True, "tradable": True}
        return dict(ETB)

    def watchlist_snapshot(self, symbols, now=None):
        return list(self.rows)

    def headlines(self, symbols, limit=8):
        return []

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


class _Book(unittest.TestCase):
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
            patch("config.MAX_GROSS_EXPOSURE_PCT", 150),
            patch("config.FALLBACK", False),
            patch("config.REENTER_WHEN_FLAT", False),
            patch("config.FALLBACK_SIZE_FACTOR", 0.5),
            patch("config.FALLBACK_TIME", time(10, 30)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()


class SessionTests(_Book):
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
        for phrase in ("breakdown", "continuation", "Failed-breakout", "VWAP reclaim", "Mean reversion",
                       "Momentum", "EMA 9/20", "Gap-and-go", "gap-fade", "Pullback to EMA9"):
            self.assertIn(phrase, SYSTEM_PROMPT)
        self.assertIn("The default is to take the trade", SYSTEM_PROMPT)
        self.assertIn("declined", SYSTEM_PROMPT)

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


def _signal(symbol, side, score, stop):
    return {"symbol": symbol, "side": side, "setup": "momentum", "quality": "full",
            "size_factor": 1, "score": score, "entry": 100, "stop": stop, "target": 97,
            "why": "1-min break"}


class _Finish:
    """Model client that declines and places nothing."""

    def __init__(self, reason):
        self.reason = reason

    class _Messages:
        def __init__(self, reason):
            self.reason = reason

        def create(self, **kwargs):
            return self

        @property
        def content(self):
            return [type("B", (), {"type": "tool_use", "name": "finish_cycle", "id": "1",
                                   "text": "", "input": {"summary": "sat out", "notes": "none",
                                                         "declined": self.reason}})()]

        stop_reason = "tool_use"

    @property
    def messages(self):
        return self._Messages(self.reason)


class FallbackTests(_Book):
    def test_decline_is_logged_when_nothing_is_opened(self):
        broker = FakeBroker([])
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            trader = Trader(broker=broker, client=_Finish("book is full"))
            # 14:00 UTC is 09:00 ET, before the fallback.
            trader.cycle({"now": "2026-12-10T14:00:00+00:00", "next_close": "2026-12-10T21:00:00+00:00"})
        self.assertTrue(any(kind == "declined" and data.get("why") == "book is full" for kind, data in logs))
        self.assertEqual(broker.events, [])

    def test_fallback_buys_the_best_signal_after_1030(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 15, 45, tzinfo=timezone.utc)  # 10:45 ET
        signals = [_signal("SPY", "short", 50, 101), _signal("QQQ", "long", 90, 99)]
        with patch("config.FALLBACK", True):
            trader._maybe_fallback({"_now_dt": now, "now": now.isoformat()}, signals)
        self.assertEqual(broker.events[0][0], "market")
        self.assertEqual(broker.events[0][1], "QQQ")
        self.assertEqual(broker.events[0][3], "buy")
        self.assertEqual(broker.events[0][2], 50)  # half of the 10% book: reduced first trade
        self.assertEqual(broker.events[0][4], 99)  # the signal's stop
        self.assertEqual(trader.risk.trades_today, 1)

    def test_fallback_skips_a_blocked_short_and_takes_the_next(self):
        broker = FakeBroker([])
        broker.unshortable.add("SPY")
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 15, 45, tzinfo=timezone.utc)
        signals = [_signal("SPY", "short", 95, 101), _signal("AAPL", "long", 70, 99)]
        with patch("config.FALLBACK", True):
            trader._maybe_fallback({"_now_dt": now, "now": now.isoformat()}, signals)
        symbols = [event[1] for event in broker.events if event[0] == "market"]
        self.assertEqual(symbols, ["AAPL"])

    def test_no_fallback_before_1030_or_when_disabled(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        early = datetime(2026, 12, 10, 14, 45, tzinfo=timezone.utc)  # 09:45 ET
        signals = [_signal("QQQ", "long", 90, 99)]
        with patch("config.FALLBACK", True):
            trader._maybe_fallback({"_now_dt": early, "now": early.isoformat()}, signals)
        self.assertEqual(broker.events, [])
        later = datetime(2026, 12, 10, 15, 45, tzinfo=timezone.utc)
        with patch("config.FALLBACK", False):
            trader._maybe_fallback({"_now_dt": later, "now": later.isoformat()}, signals)
        self.assertEqual(broker.events, [])

    def test_reenter_when_flat_uses_full_size(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        trader.risk.trades_today = 2
        broker.quote = lambda symbol: {"symbol": symbol, "bid": 100.0, "ask": 100.0}
        now = datetime(2026, 12, 10, 16, 0, tzinfo=timezone.utc)  # 11:00 ET
        with patch("config.FALLBACK", True), patch("config.REENTER_WHEN_FLAT", True):
            trader._maybe_fallback({"_now_dt": now, "now": now.isoformat()},
                                   [_signal("QQQ", "long", 80, 99)])
        self.assertEqual(broker.events[0][2], 100)  # full 10% of a 100k book at $100


if __name__ == "__main__":
    unittest.main()
