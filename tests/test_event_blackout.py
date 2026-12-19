"""Event blackout: macro release windows, earnings-day skips, and engine wiring."""
import time as _time
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import config
import event_blackout as eb
from agent import Trader

from tests.test_session import FakeBroker

ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=ET)


class _Base(unittest.TestCase):
    def setUp(self):
        eb.reset_cache()
        self.patches = [
            patch.object(config, "EVENT_BLACKOUT_ENABLED", True),
            patch.object(config, "MACRO_BLACKOUT_MINUTES", 15),
            patch.object(config, "MACRO_BLACKOUT_EVENTS", ""),
            patch.object(config, "EARNINGS_BLACKOUT_ENABLED", True),
            patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", ""),
            patch.object(config, "EARNINGS_BLACKOUT_NEXT_DAY", False),
            patch.object(config, "EARNINGS_LOOKUP_ENABLED", False),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        eb.reset_cache()


class MacroTests(_Base):
    def test_fomc_decision_window_covers_statement_and_press_conference(self):
        # Jan 27, 2027 decision: 1:45 PM to 2:45 PM ET.
        self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 13, 44, 59)))
        for h, m in ((13, 45), (14, 0), (14, 20), (14, 30), (14, 44)):
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 1, 27, h, m)),
                             "macro_blackout:FOMC rate decision", (h, m))
        self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 14, 45)))

    def test_fomc_minutes_window(self):
        self.assertEqual(eb.stock_entry_block("QQQ", et(2026, 12, 30, 13, 50)),
                         "macro_blackout:FOMC minutes")
        self.assertEqual(eb.stock_entry_block("QQQ", et(2026, 12, 30, 14, 14)),
                         "macro_blackout:FOMC minutes")
        self.assertIsNone(eb.stock_entry_block("QQQ", et(2026, 12, 30, 14, 15)))
        self.assertIsNone(eb.stock_entry_block("QQQ", et(2026, 12, 30, 13, 44)))

    def test_premarket_releases_do_not_block_the_open_by_default(self):
        # CPI Jan 13, 2027 8:30 AM ET: window 8:15-8:45, before the 9:30 open.
        active, _ = eb.macro_status(et(2027, 1, 13, 8, 30))
        self.assertEqual([a["label"] for a in active], ["CPI"])
        self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 13, 9, 30)))
        # Jobs Feb 5 and PCE Dec 23 are pre-market too.
        self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 2, 5, 9, 31)))
        self.assertIsNone(eb.stock_entry_block("SPY", et(2026, 12, 23, 9, 31)))
        with patch.object(config, "MACRO_BLACKOUT_MINUTES", 75):
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 1, 13, 9, 40)),
                             "macro_blackout:CPI")

    def test_custom_minutes(self):
        with patch.object(config, "MACRO_BLACKOUT_MINUTES", 5):
            self.assertIsNone(eb.stock_entry_block("SPY", et(2026, 12, 30, 13, 54)))
            self.assertIsNotNone(eb.stock_entry_block("SPY", et(2026, 12, 30, 13, 55)))
            # FOMC: 1:55 PM to 2:35 PM.
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 13, 54)))
            self.assertIsNotNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 13, 55)))
            self.assertIsNotNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 14, 34)))
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 14, 35)))

    def test_master_switch_off(self):
        with patch.object(config, "EVENT_BLACKOUT_ENABLED", False), \
                patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "NVDA:2027-02-25"):
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 14, 0)))
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 25, 11, 0)))
            view = eb.status(et(2027, 1, 27, 14, 0))
            self.assertFalse(view["enabled"])
            self.assertFalse(view["macro"]["active"])

    def test_eastern_time_across_dst(self):
        # Winter (EST, UTC-5): 2:00 PM ET = 19:00 UTC.
        self.assertEqual(eb.stock_entry_block("SPY", datetime(2027, 1, 27, 19, 0, tzinfo=timezone.utc)),
                         "macro_blackout:FOMC rate decision")
        self.assertIsNone(eb.stock_entry_block("SPY", datetime(2027, 1, 27, 18, 0, tzinfo=timezone.utc)))
        # Summer (EDT, UTC-4): 2:00 PM ET = 18:00 UTC.
        self.assertEqual(eb.stock_entry_block("SPY", datetime(2027, 6, 9, 18, 0, tzinfo=timezone.utc)),
                         "macro_blackout:FOMC rate decision")
        self.assertIsNone(eb.stock_entry_block("SPY", datetime(2027, 6, 9, 19, 0, tzinfo=timezone.utc)))
        # A Pacific-time input is converted, not read as ET.
        pt = ZoneInfo("America/Los_Angeles")
        self.assertIsNotNone(eb.stock_entry_block("SPY", datetime(2027, 6, 9, 11, 0, tzinfo=pt)))
        # Naive values are UTC, matching the engine clock.
        self.assertIsNotNone(eb.stock_entry_block("SPY", datetime(2027, 6, 9, 18, 0)))
        self.assertIsNotNone(eb.stock_entry_block("SPY", "2027-06-09T18:00:00Z"))

    def test_custom_events_env(self):
        with patch.object(config, "MACRO_BLACKOUT_EVENTS",
                          "ISM@2027-01-05T10:00;JOLTS@2027-01-06 10:00;garbage;X@notatime"):
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 1, 5, 9, 50)), "macro_blackout:ISM")
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 1, 6, 10, 10)), "macro_blackout:JOLTS")
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 5, 10, 15)))
        with patch.object(config, "MACRO_BLACKOUT_EVENTS",
                          '[{"label": "Fed chair speech", "time": "2027-03-03T15:00:00Z"},'
                          ' {"label": "Halt window", "start": "2027-03-04T10:00", "end": "2027-03-04T11:30"}]'):
            # 15:00 UTC in March is 10:00 AM EST.
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 3, 3, 10, 5)),
                             "macro_blackout:Fed chair speech")
            self.assertEqual(eb.stock_entry_block("SPY", et(2027, 3, 4, 11, 0)),
                             "macro_blackout:Halt window")
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 3, 4, 11, 30)))
        with patch.object(config, "MACRO_BLACKOUT_EVENTS", "[not json"):
            self.assertEqual(eb.custom_events(), [])

    def test_calendar_covers_late_2026_through_2027(self):
        kinds = {}
        for e in eb.macro_events():
            if e["at"].year == 2027:
                kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
        self.assertEqual(kinds, {"cpi": 12, "nfp": 12, "pce": 12, "fomc": 8,
                                 "fomc_press": 8, "fomc_minutes": 8})
        self.assertTrue(all(e["at"].tzinfo is not None for e in eb.macro_events()))

    def test_status_next_event(self):
        view = eb.status(et(2026, 12, 19, 10, 0))
        self.assertEqual(view["macro"]["next_event"]["label"], "PCE")
        self.assertEqual(view["macro"]["next_event"]["at_et"], "2026-12-23 08:30 ET")
        view = eb.status(et(2027, 1, 27, 14, 35))
        self.assertTrue(view["macro"]["active"])
        self.assertEqual(view["macro"]["active_windows"][0]["start_et"], "2027-01-27 13:45 ET")
        self.assertEqual(view["macro"]["active_windows"][0]["end_et"], "2027-01-27 14:45 ET")


PAGE = 'x,earningsDate:"{d}",earningsDateLabel:"{l}",description:"y"'


class EarningsTests(_Base):
    def test_override_blocks_only_that_ticker_on_that_day(self):
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "NVDA:2027-02-24,AAPL:2027-01-29"):
            self.assertEqual(eb.stock_entry_block("nvda", et(2027, 2, 24, 10, 0)),
                             "earnings_blackout:NVDA")
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 25, 10, 0)))
            self.assertIsNone(eb.stock_entry_block("AAPL", et(2027, 2, 24, 10, 0)))
            self.assertEqual(eb.stock_entry_block("AAPL", et(2027, 1, 29, 15, 0)),
                             "earnings_blackout:AAPL")

    def test_earnings_day_is_the_et_calendar_day(self):
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "NVDA:2027-02-24"):
            # 01:00 UTC Feb 25 is still 8:00 PM ET Feb 24.
            self.assertIsNotNone(eb.stock_entry_block("NVDA", datetime(2027, 2, 25, 1, 0, tzinfo=timezone.utc)))
            # 01:00 UTC Feb 24 is 8:00 PM ET Feb 23.
            self.assertIsNone(eb.stock_entry_block("NVDA", datetime(2027, 2, 24, 1, 0, tzinfo=timezone.utc)))

    def test_next_day_option(self):
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "AAPL:2027-01-28"):
            self.assertIsNone(eb.stock_entry_block("AAPL", et(2027, 1, 29, 10, 0)))
            with patch.object(config, "EARNINGS_BLACKOUT_NEXT_DAY", True):
                self.assertIsNotNone(eb.stock_entry_block("AAPL", et(2027, 1, 29, 10, 0)))
        # Friday report -> Monday is the next trading day.
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "AAPL:2027-01-29"), \
                patch.object(config, "EARNINGS_BLACKOUT_NEXT_DAY", True):
            self.assertIsNotNone(eb.stock_entry_block("AAPL", et(2027, 2, 1, 10, 0)))

    def test_etfs_are_ignored_even_with_an_override(self):
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "SPY:2027-02-24,TQQQ:2027-02-24"):
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 2, 24, 10, 0)))
            self.assertIsNone(eb.stock_entry_block("TQQQ", et(2027, 2, 24, 10, 0)))
        view = eb.status(et(2027, 2, 24, 10, 0))
        self.assertEqual(view["earnings"]["skipped_etfs"], ["IWM", "QQQ", "SOXL", "SPY", "TQQQ"])

    def test_earnings_switch_off(self):
        with patch.object(config, "EARNINGS_BLACKOUT_ENABLED", False), \
                patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "NVDA:2027-02-24"):
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 24, 10, 0)))
            self.assertIsNotNone(eb.stock_entry_block("NVDA", et(2027, 1, 27, 14, 0)))

    def test_parse_page(self):
        self.assertEqual(eb.parse_earnings_page(PAGE.format(d="Jan 28, 2027", l="Est. Earnings")),
                         (date(2027, 1, 28), "Est. Earnings"))
        self.assertEqual(eb.parse_earnings_page("<html>nothing</html>"), (None, ""))

    def _wait(self, sym, day):
        for _ in range(200):
            row = eb._EARNINGS.get(sym)
            if row and row["day"] == day and sym not in eb._PENDING:
                return row
            _time.sleep(0.01)
        self.fail(f"lookup for {sym} did not finish")

    def test_lookup_is_cached_once_per_day_and_blocks_on_earnings_day(self):
        calls = []

        def fake(sym, timeout=None):
            calls.append(sym)
            return date(2027, 1, 28), "Est. Earnings"

        with patch.object(config, "EARNINGS_LOOKUP_ENABLED", True), \
                patch.object(eb, "fetch_earnings_date", fake):
            eb.warm_earnings_cache(et(2027, 1, 28, 9, 31))
            self._wait("AAPL", date(2027, 1, 28))
            self.assertEqual(eb.stock_entry_block("AAPL", et(2027, 1, 28, 9, 35)),
                             "earnings_blackout:AAPL")
            for _ in range(5):
                eb.stock_entry_block("AAPL", et(2027, 1, 28, 10, 0))
                eb.status(et(2027, 1, 28, 10, 0))
            self.assertEqual(calls.count("AAPL"), 1)
            self.assertNotIn("SPY", calls)
            # Next day: one fresh lookup.
            eb.warm_earnings_cache(et(2027, 1, 29, 9, 31))
            self._wait("AAPL", date(2027, 1, 29))
            self.assertEqual(calls.count("AAPL"), 2)
            self.assertIsNone(eb.stock_entry_block("AAPL", et(2027, 1, 29, 10, 0)))

    def test_lookup_failure_fails_open_without_raising(self):
        calls = []

        def boom(sym, timeout=None):
            calls.append(sym)
            raise TimeoutError("timed out")

        with patch.object(config, "EARNINGS_LOOKUP_ENABLED", True), \
                patch.object(eb, "fetch_earnings_date", boom), \
                patch.object(eb, "_log") as log:
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 24, 10, 0)))
            self._wait("NVDA", date(2027, 2, 24))
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 24, 10, 1)))
            self.assertEqual(calls.count("NVDA"), 1)  # no retry storm within the day
            view = eb.status(et(2027, 2, 24, 10, 0))
            self.assertEqual(view["earnings"]["dates"]["NVDA"]["source"], "lookup_failed")
            self.assertEqual(view["earnings"]["blocked_today"], [])
            self.assertTrue(any(c.args and c.args[0] == "event_blackout" for c in log.call_args_list))

    def test_override_wins_over_lookup(self):
        with patch.object(config, "EARNINGS_LOOKUP_ENABLED", True), \
                patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "NVDA:2027-02-24"), \
                patch.object(eb, "fetch_earnings_date", side_effect=AssertionError("no lookup")):
            self.assertEqual(eb.stock_entry_block("NVDA", et(2027, 2, 24, 10, 0)),
                             "earnings_blackout:NVDA")

    def test_slow_lookup_never_stalls_the_entry_check(self):
        def slow(sym, timeout=None):
            _time.sleep(2)
            return date(2027, 2, 24), ""

        with patch.object(config, "EARNINGS_LOOKUP_ENABLED", True), \
                patch.object(eb, "fetch_earnings_date", slow):
            t0 = _time.monotonic()
            self.assertIsNone(eb.stock_entry_block("NVDA", et(2027, 2, 24, 10, 0)))
            eb.status(et(2027, 2, 24, 10, 0))
            self.assertLess(_time.monotonic() - t0, 0.5)

    def test_internal_error_fails_open(self):
        with patch.object(eb, "macro_status", side_effect=RuntimeError("bug")), \
                patch.object(eb, "_log"):
            self.assertIsNone(eb.stock_entry_block("SPY", et(2027, 1, 27, 14, 0)))
            self.assertIn("error", eb.status(et(2027, 1, 27, 14, 0)))


class EngineTests(_Base):
    def trader(self, positions=None, now=None):
        broker = FakeBroker(positions or [])
        t = Trader(broker=broker, client=object(), books=None)
        t._cycle_now = now
        return t, broker

    def test_macro_blackout_blocks_new_entry_and_logs_reason(self):
        t, broker = self.trader(now=et(2027, 1, 27, 14, 5))
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
            short = t.place_order({"symbol": "QQQ", "qty": 5, "side": "sell", "stop": 101, "reason": "vwap"})
        self.assertEqual(out, {"blocked": "macro_blackout:FOMC rate decision"})
        self.assertIn("blocked", short)
        self.assertEqual(broker.events, [])
        self.assertEqual(t.risk.trades_today, 0)
        self.assertIn(("blocked", {"symbol": "SPY", "qty": 10, "side": "buy",
                                   "why": "macro_blackout:FOMC rate decision"}), logs)

    def test_entry_allowed_outside_window(self):
        t, broker = self.trader(now=et(2027, 1, 27, 13, 30))
        with patch("agent.log"):
            out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
        self.assertTrue(out["submitted"])

    def test_earnings_blackout_blocks_new_entry_for_that_symbol_only(self):
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "AAPL:2026-12-18"):
            t, broker = self.trader(now=et(2026, 12, 18, 10, 0))
            with patch("agent.log"):
                out = t.place_order({"symbol": "AAPL", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
                other = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
        self.assertEqual(out, {"blocked": "earnings_blackout:AAPL"})
        self.assertTrue(other["submitted"])

    def test_exits_still_run_during_blackout(self):
        held = [{"symbol": "AAPL", "qty": 10, "side": "long", "market_value": 1000, "price": 100}]
        with patch.object(config, "EARNINGS_BLACKOUT_OVERRIDES", "AAPL:2027-01-27"):
            t, broker = self.trader(held, now=et(2027, 1, 27, 14, 0))
            t.risk.record_stop("AAPL", 95)
            with patch("agent.log"):
                out = t.place_order({"symbol": "AAPL", "qty": 10, "side": "sell", "reason": "target"})
        self.assertTrue(out["submitted"])
        self.assertEqual(out["intent"], "close")
        self.assertEqual(broker.events, [("close", "AAPL", None)])

    def test_short_cover_still_runs_during_blackout(self):
        held = [{"symbol": "SPY", "qty": -10, "side": "short", "market_value": -1000, "price": 100}]
        t, broker = self.trader(held, now=et(2026, 12, 30, 14, 0))
        t.risk.record_stop("SPY", 105)
        with patch("agent.log"):
            out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "reason": "target"})
        self.assertTrue(out["submitted"])
        self.assertEqual(out["intent"], "close")

    def test_trailing_stop_and_eod_flatten_still_run_during_blackout(self):
        held = [{"symbol": "AAPL", "qty": 10, "side": "long", "market_value": 1100, "price": 110}]
        t, broker = self.trader(held, now=et(2027, 1, 27, 14, 0))
        t._trail_plans["AAPL"] = {"setup": "or_break", "side": "long", "entry": 100.0,
                                  "stop": 98.0, "initial_stop": 98.0, "initial_risk": 2.0,
                                  "peak": 100.0}
        with patch("agent.log"), patch.object(config, "OR_BREAK_TRAIL", True):
            t._manage_or_break_trails()
        self.assertTrue(any(e[0] in ("stop", "cancel") for e in broker.events), broker.events)
        self.assertGreater(t._trail_plans["AAPL"]["stop"], 98.0)

        now = et(2027, 1, 27, 14, 0)
        close = now + timedelta(minutes=5)
        clock = {"is_open": True, "now": now.isoformat(), "next_close": close.isoformat(),
                 "next_open": now.isoformat(), "_now_dt": now, "_next_close_dt": close}
        t2, broker2 = self.trader(held)
        t2.cycle = lambda clock: (_ for _ in ()).throw(AssertionError("cycle should not run"))
        with patch("agent.log"):
            t2.step(clock)
        self.assertTrue(broker2.closed)

    def test_fallback_entry_is_blocked_too(self):
        # The 10:30 fallback goes through place_order, so it hits the same gate.
        with patch.object(config, "MACRO_BLACKOUT_EVENTS", "Test@2026-12-18T10:30"):
            t, broker = self.trader(now=et(2026, 12, 18, 10, 31))
            with patch("agent.log"):
                out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99,
                                     "reason": "fallback momentum"})
        self.assertEqual(out, {"blocked": "macro_blackout:Test"})


class DashboardTests(_Base):
    def test_state_includes_event_blackout(self):
        import app as dashboard
        with patch.object(dashboard, "PASSWORD", ""), \
                patch.object(dashboard.broker, "account", side_effect=RuntimeError("offline")), \
                patch.object(dashboard.broker, "positions", return_value=[]), \
                patch.object(dashboard.broker, "clock", side_effect=RuntimeError("offline"), create=True):
            body = dashboard.app.test_client().get("/api/state").get_json()
        self.assertIn("event_blackout", body)
        self.assertIn("macro", body["event_blackout"])
        self.assertIn("earnings", body["event_blackout"])
        self.assertIn("research", body)


if __name__ == "__main__":
    unittest.main()
