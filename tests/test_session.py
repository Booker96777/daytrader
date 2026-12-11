"""End-of-day and daily-loss exits flatten shorts, and a short entry carries a stop."""
import json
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

    def close_position(self, symbol, qty=None):
        self.events.append(("close", symbol, qty))
        return {"order_id": "close-position", "status": "submitted"}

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
        self.assertEqual(broker.events, [("close", "SPY", None)])
        self.assertNotIn("SPY", trader.risk.stops)
        self.assertEqual(trader.risk.trades_today, 0)

    def test_partial_cover_rearms_the_stop(self):
        broker = FakeBroker([{"symbol": "SPY", "qty": -10, "side": "short",
                              "market_value": -1000, "price": 100}])
        trader = Trader(broker=broker, client=object())
        trader.risk.record_stop("SPY", 105)
        trader.place_order({"symbol": "SPY", "qty": 4, "side": "buy", "reason": "scale out"})
        self.assertEqual(broker.events, [
            ("close", "SPY", 4),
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
        # Short stops round up, away from the bid, so a half cent can't fail the one-cent rule.
        self.assertEqual(opened.stop_loss.stop_price, 110.13)
        long_stop = build_order_request("SPY", 10, "buy", stop=110.126, intent="open")
        self.assertEqual(long_stop.stop_loss.stop_price, 110.12)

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


HELD = ('{"available":"0","code":40310000,"existing_qty":"3","held_for_orders":"3",'
        '"message":"insufficient qty available for order (requested: 3, available: 0)"}')


class ClockAndFlattenTests(_Book):
    def test_text_fallback_time_does_not_crash_a_declined_cycle(self):
        # Unset FALLBACK_TIME used to stay the string "10:30", and every declined
        # cycle died on datetime.time < str right after the declined log.
        broker = FakeBroker([])
        logs = []
        now = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))), \
                patch("config.FALLBACK", True), patch("config.FALLBACK_TIME", "10:30"):
            trader = Trader(broker=broker, client=_Finish("nothing qualified"))
            trader.cycle({"now": now.isoformat(), "next_close": "2026-12-10T21:00:00+00:00",
                          "_now_dt": now.isoformat()})
        self.assertTrue(any(kind == "declined" for kind, _data in logs))
        self.assertFalse(any(kind == "error" for kind, _data in logs))
        self.assertEqual(broker.events, [])

    def test_text_fallback_time_still_enters_after_1030(self):
        broker = FakeBroker([])
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 15, 45, tzinfo=timezone.utc)  # 10:45 ET
        with patch("config.FALLBACK", True), patch("config.FALLBACK_TIME", "10:30"):
            trader._maybe_fallback({"_now_dt": now.isoformat(), "now": now.isoformat()},
                                   [_signal("QQQ", "long", 90, 99)])
        self.assertEqual(broker.events[0][1], "QQQ")
        self.assertEqual(broker.events[0][3], "buy")

    def test_declined_cycle_still_flattens_at_the_close(self):
        broker = FakeBroker([{"symbol": "GOOGL", "qty": -3, "side": "short", "market_value": -510}])
        logs = []
        midday = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))), \
                patch("config.FALLBACK", True), patch("config.FALLBACK_TIME", "10:30"):
            trader = Trader(broker=broker, client=_Finish("nothing qualified"))
            trader.cycle({"now": midday.isoformat(), "next_close": "2026-12-10T21:00:00+00:00",
                          "_now_dt": midday.isoformat()})
            flatten_at = datetime(2026, 12, 10, 20, 55, tzinfo=timezone.utc)  # 15:55 ET
            delay = trader.step(clock(flatten_at, flatten_at + timedelta(minutes=5)))
        self.assertFalse(any(kind == "error" for kind, _data in logs))
        self.assertTrue(broker.closed)
        self.assertEqual(delay, 60)

    def test_flatten_accepts_iso_clock_strings(self):
        broker = FakeBroker([{"symbol": "GOOGL", "qty": -3, "side": "short"}])
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 20, 55, tzinfo=timezone.utc)
        close = now + timedelta(minutes=5)
        raw = {"is_open": True, "now": now.isoformat(), "next_close": close.isoformat(),
               "next_open": now.isoformat(), "_now_dt": now.isoformat(),
               "_next_close_dt": close.isoformat()}
        delay = trader.step(raw)
        self.assertTrue(broker.closed)
        self.assertEqual(delay, 60)

    def test_end_of_day_flatten_cancels_a_resting_stop(self):
        # Stock flatten closes equities through close_position (cancel_orders=true)
        # and leaves the crypto book open.
        cancelled = []
        deleted = []

        def pos(symbol, side, qty, asset_class):
            return type("P", (), {
                "symbol": symbol, "side": side, "qty": qty, "asset_class": asset_class,
                "avg_entry_price": "180", "current_price": "170",
                "market_value": "-510", "unrealized_pl": "30", "unrealized_plpc": "0.05",
            })()

        class Trading:
            def get_all_positions(self):
                return [
                    pos("GOOGL", "short", "3", "us_equity"),
                    pos("BTC/USD", "long", "0.1", "crypto"),
                ]

            def get_orders(self, _req):
                leg = type("L", (), {"id": "stop-leg", "symbol": "GOOGL", "legs": None})()
                return [type("O", (), {"id": "oto-parent", "symbol": "GOOGL", "legs": [leg]})()]

            def cancel_order_by_id(self, oid):
                cancelled.append(str(oid))

            def delete(self, path, params=None):
                deleted.append((path, dict(params or {})))
                return {"id": "flat-1", "status": "accepted"}

        broker = Broker.__new__(Broker)
        broker.trading = Trading()
        trader = Trader(broker=broker, client=object())
        now = datetime(2026, 12, 10, 20, 55, tzinfo=timezone.utc)
        trader.step(clock(now, now + timedelta(minutes=5)))
        self.assertEqual(deleted, [("/positions/GOOGL", {"cancel_orders": True})])
        self.assertCountEqual(cancelled, ["oto-parent", "stop-leg"])


class CloseHeldSharesTests(_Book):
    def test_cover_does_not_call_a_held_position_unprotected(self):
        broker = FakeBroker([{"symbol": "GOOGL", "qty": -3, "side": "short",
                              "market_value": -510, "price": 170}])

        def close_position(symbol, qty=None):
            broker.events.append(("close", symbol, qty))
            raise RuntimeError(HELD)

        broker.close_position = close_position
        trader = Trader(broker=broker, client=object())
        trader.risk.record_stop("GOOGL", 180)
        logs = []
        with patch("config.WATCHLIST", ["SPY", "QQQ", "AAPL", "GOOGL"]), \
                patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            out = trader.place_order({"symbol": "GOOGL", "qty": 3, "side": "buy", "reason": "free a slot"})
        self.assertIn("error", out)
        self.assertNotIn("submitted", out)
        blob = " ".join(json.dumps(data) for _kind, data in logs)
        self.assertNotIn("without a stop", blob)
        self.assertIn("resting order", blob)
        self.assertNotIn(("stop",), [event[:1] for event in broker.events])
        self.assertEqual(trader.risk.stops["GOOGL"], 180)

    def test_close_position_sends_cancel_orders_and_retries_when_held(self):
        calls = {"n": 0}
        cancelled = []
        seen = {}

        class Trading:
            def get_orders(self, _req):
                return [type("O", (), {"id": "stop-1", "symbol": "GOOGL", "legs": None})()]

            def cancel_order_by_id(self, oid):
                cancelled.append(str(oid))

            def delete(self, path, params=None):
                calls["n"] += 1
                seen["path"] = path
                seen["params"] = params
                if calls["n"] == 1:
                    raise RuntimeError(HELD)
                return {"id": "cover-1", "status": "accepted"}

        broker = Broker.__new__(Broker)
        broker.trading = Trading()
        out = broker.close_position("googl", qty=3)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(seen["path"], "/positions/GOOGL")
        self.assertEqual(seen["params"], {"cancel_orders": True, "qty": "3"})
        self.assertIn("stop-1", cancelled)
        self.assertEqual(out["order_id"], "cover-1")

    def test_full_close_omits_qty_and_still_cancels(self):
        seen = {}

        class Trading:
            def get_orders(self, _req):
                return []

            def cancel_order_by_id(self, _oid):
                raise AssertionError("nothing to cancel")

            def delete(self, path, params=None):
                seen["path"] = path
                seen["params"] = dict(params)
                return {"id": "flat-1", "status": "accepted"}

        broker = Broker.__new__(Broker)
        broker.trading = Trading()
        out = broker.close_position("GOOGL")
        self.assertEqual(seen["params"], {"cancel_orders": True})
        self.assertEqual(out["status"], "accepted")


class StaleStopTests(_Book):
    def test_live_quote_blocks_a_stop_the_market_has_traded_through(self):
        broker = FakeBroker([])
        broker.quote = lambda symbol: {"symbol": symbol, "bid": 175.51, "ask": 175.60}
        trader = Trader(broker=broker, client=object())
        out = trader.place_order({
            "symbol": "SPY", "qty": 10, "side": "sell", "stop": 175.40, "target": 170,
            "reason": "stale short stop",
        })
        self.assertIn("invalidated", out["blocked"])
        self.assertIn("175.51", out["blocked"])
        self.assertEqual(broker.events, [])
        self.assertEqual(trader.risk.trades_today, 0)

        broker.quote = lambda symbol: {"symbol": symbol, "bid": 251.80, "ask": 251.90}
        out = trader.place_order({
            "symbol": "QQQ", "qty": 10, "side": "buy", "stop": 251.95, "target": 260,
            "reason": "stale long stop",
        })
        self.assertIn("invalidated", out["blocked"])
        self.assertIn("251.90", out["blocked"])
        self.assertEqual(broker.events, [])

    def test_stop_one_cent_through_is_nudged_onto_the_valid_tick(self):
        broker = FakeBroker([])
        broker.quote = lambda symbol: {"symbol": symbol, "bid": 100.0, "ask": 100.10}
        trader = Trader(broker=broker, client=object())
        out = trader.place_order({
            "symbol": "SPY", "qty": 10, "side": "buy", "stop": 100.10, "target": 102,
            "reason": "tight long",
        })
        self.assertTrue(out["submitted"])
        self.assertEqual(broker.events, [("market", "SPY", 10, "buy", 100.09, "open")])
        self.assertEqual(trader.risk.stops["SPY"], 100.09)

    def test_broker_base_price_one_tick_off_is_retried(self):
        broker = FakeBroker([])
        broker.quote = lambda symbol: {"symbol": symbol, "bid": 100.0, "ask": 100.20}
        sent = []

        def market_order(symbol, qty, side, stop=None, intent="open"):
            sent.append(stop)
            if len(sent) == 1:
                raise RuntimeError(
                    '{"base_price":"100.10","code":42210000,'
                    '"message":"stop_loss.stop_price must be <= base_price - 0.01"}'
                )
            broker.events.append(("market", symbol, qty, side, stop, intent))
            return {"order_id": "1", "status": "accepted"}

        broker.market_order = market_order
        trader = Trader(broker=broker, client=object())
        out = trader.place_order({
            "symbol": "SPY", "qty": 10, "side": "buy", "stop": 100.10, "target": 102,
            "reason": "broker base moved a tick",
        })
        self.assertTrue(out["submitted"])
        self.assertEqual(sent, [100.10, 100.09])
        self.assertEqual(trader.risk.stops["SPY"], 100.09)
        self.assertEqual(trader.risk.trades_today, 1)

    def test_broker_base_price_through_the_stop_is_blocked_not_errored(self):
        broker = FakeBroker([])
        broker.quote = lambda symbol: {"symbol": symbol, "bid": 175.20, "ask": 175.30}
        logs = []

        def market_order(symbol, qty, side, stop=None, intent="open"):
            broker.events.append(("market", symbol, qty, side, stop, intent))
            raise RuntimeError(
                '{"base_price":"175.51","code":42210000,'
                '"message":"stop_loss.stop_price must be >= base_price + 0.01"}'
            )

        broker.market_order = market_order
        trader = Trader(broker=broker, client=object())
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            out = trader.place_order({
                "symbol": "SPY", "qty": 10, "side": "sell", "stop": 175.40, "target": 170,
                "reason": "fast move",
            })
        self.assertIn("invalidated", out["blocked"])
        self.assertNotIn("error", out)
        self.assertEqual(len(broker.events), 1)
        self.assertFalse(any(kind == "error" for kind, _data in logs))
        self.assertTrue(any(kind == "blocked" for kind, _data in logs))
        self.assertEqual(trader.risk.trades_today, 0)


if __name__ == "__main__":
    unittest.main()
