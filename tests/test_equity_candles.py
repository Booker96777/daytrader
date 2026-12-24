"""1H equity candles stay readable when a minute holds a single snapshot."""
import json
import os
import subprocess
import unittest

PAGE = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")


def page():
    with open(PAGE) as handle:
        return handle.read()


def run_candles(line, max_n=76):
    html = page()
    start = html.index("const EQ_BUCKETS")
    end = html.index("function drawEquity")
    script = html[start:end] + """
const line = %s;
const candles = eqCandles(line, %d);
process.stdout.write(JSON.stringify(candles));
""" % (json.dumps(line), max_n)
    try:
        out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise unittest.SkipTest("node is not installed")
    return json.loads(out.stdout)


def minute_line(equities, start_ms=1_798_120_020_000):
    """One snapshot near the middle of each successive minute."""
    return [{"t": start_ms + i * 60_000 + 20_000, "eq": eq} for i, eq in enumerate(equities)]


class EquityCandlePageTests(unittest.TestCase):
    def test_page_keeps_fine_full_width_candles_and_chains_opens(self):
        html = page()
        self.assertIn("cs[i].open = prev", html)
        self.assertIn("previous close forward", html)
        self.assertIn("const maxN = iw < 420 ? 76 : 92", html)
        self.assertIn("slot * 0.71", html)
        self.assertIn("EQ_BUCKETS = [60e3", html)
        self.assertIn("eqIsStockSession", html)
        self.assertIn("fillHole", html)
        self.assertIn("eqflat", html)
        self.assertIn("eqQuietCuts", html)
        self.assertIn("eqIsQuietCandle", html)


class EquityCandleBuilderTests(unittest.TestCase):
    def test_one_snapshot_minutes_draw_the_move_from_the_previous_close(self):
        candles = run_candles(minute_line([100.0, 110.0, 104.0, 104.0, 120.0]))
        self.assertEqual(len(candles), 5)
        self.assertEqual(candles[0]["size"], 60_000)
        self.assertEqual((candles[0]["open"], candles[0]["close"]), (100.0, 100.0))
        self.assertEqual((candles[1]["open"], candles[1]["close"], candles[1]["high"], candles[1]["low"]),
                         (100.0, 110.0, 110.0, 100.0))
        self.assertEqual((candles[2]["open"], candles[2]["close"], candles[2]["high"], candles[2]["low"]),
                         (110.0, 104.0, 110.0, 104.0))
        self.assertEqual((candles[3]["open"], candles[3]["close"]), (104.0, 104.0))
        self.assertEqual((candles[4]["open"], candles[4]["close"]), (104.0, 120.0))
        bodies = [abs(c["close"] - c["open"]) for c in candles[1:]]
        self.assertEqual(bodies, [10.0, 6.0, 0.0, 16.0])

    def test_intra_minute_high_and_low_still_include_every_snapshot(self):
        start = 1_798_120_020_000  # aligned to a UTC minute
        line = [
            {"t": start + 5_000, "eq": 100.0},
            {"t": start + 65_000, "eq": 101.0},
            {"t": start + 80_000, "eq": 108.0},
            {"t": start + 95_000, "eq": 99.0},
            {"t": start + 110_000, "eq": 103.0},
        ]
        candles = run_candles(line)
        self.assertEqual(len(candles), 2)
        second = candles[1]
        self.assertEqual(second["open"], 100.0)
        self.assertEqual(second["close"], 103.0)
        self.assertEqual(second["high"], 108.0)
        self.assertEqual(second["low"], 99.0)
        self.assertEqual(second["n"], 4)

    def test_a_gap_between_minutes_is_drawn_on_the_next_candle(self):
        start = 1_798_120_020_000  # aligned to a UTC minute
        line = [
            {"t": start + 10_000, "eq": 50.0},
            {"t": start + 3 * 60_000 + 10_000, "eq": 57.5},
        ]
        candles = run_candles(line)
        self.assertEqual(len(candles), 2)
        self.assertEqual(candles[1]["open"], 50.0)
        self.assertEqual(candles[1]["close"], 57.5)
        self.assertEqual(candles[1]["high"], 57.5)
        self.assertEqual(candles[1]["low"], 50.0)

    def test_one_hour_of_sparse_snapshots_still_uses_one_minute_buckets(self):
        equities = [97500.0 + (i % 7) * 3.5 for i in range(50)]
        candles = run_candles(minute_line(equities), max_n=76)
        self.assertEqual(candles[0]["size"], 60_000)
        self.assertEqual(len(candles), 50)
        for prev, cur in zip(candles, candles[1:]):
            self.assertEqual(cur["open"], prev["close"])


def run_quiet(range_name, span, candles):
    html = page()
    start = html.index("function eqQuietCuts")
    end = html.index("function eqCandles")
    script = html[start:end] + """
const cuts = eqQuietCuts(%s, %s);
const flags = %s.map(c => eqIsQuietCandle(c, cuts));
process.stdout.write(JSON.stringify(flags));
""" % (json.dumps(range_name), span, json.dumps(candles))
    try:
        out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise unittest.SkipTest("node is not installed")
    return json.loads(out.stdout)


class EquityQuietLineTests(unittest.TestCase):
    def test_one_hour_keeps_small_real_candles_and_only_flattens_a_flat_bucket(self):
        flags = run_quiet("1H", 299.0, [
            {"open": 97500.0, "close": 97512.0, "high": 97514.0, "low": 97498.0},
            {"open": 97439.55, "close": 97439.55, "high": 97439.55, "low": 97439.55},
        ])
        self.assertEqual(flags, [False, True])

    def test_longer_ranges_treat_a_slow_quiet_drift_as_inactive(self):
        drift = [
            {"open": 97620.0, "close": 97612.0, "high": 97622.0, "low": 97610.0},
            {"open": 97612.0, "close": 97605.0, "high": 97614.0, "low": 97603.0},
            {"open": 97605.0, "close": 97720.0, "high": 97725.0, "low": 97600.0},
        ]
        self.assertEqual(run_quiet("1D", 481.5, drift), [True, True, False])
        quiet_7d = {"open": 97800.0, "close": 97760.0, "high": 97810.0, "low": 97750.0}
        move_7d = {"open": 97800.0, "close": 97640.0, "high": 97820.0, "low": 97620.0}
        self.assertEqual(run_quiet("7D", 1536.7, [quiet_7d, move_7d]), [True, False])
        self.assertEqual(run_quiet("ALL", 1536.7, [quiet_7d, move_7d]), [True, False])


def run_model(range_name, chart, now_iso):
    html = page()
    start = html.index("const EQ_SPAN")
    end = html.index("function eqMarkColor")
    script = html[start:end] + """
const model = eqModel(%s, %s, Date.parse(%s));
process.stdout.write(JSON.stringify(model));
""" % (json.dumps(range_name), json.dumps(chart), json.dumps(now_iso))
    try:
        out = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise unittest.SkipTest("node is not installed")
    return json.loads(out.stdout)


def pt(ts, equity, cash=None, deployed=0.0):
    cash = equity if cash is None else cash
    return {"ts": ts, "equity": equity, "cash": cash, "deployed": deployed, "day_pnl": 0.0, "total_pnl": 0.0}


class EquitySessionModelTests(unittest.TestCase):
    def test_overnight_weekend_and_holiday_snapshots_leave_the_line(self):
        chart = {"points": [
            pt("2026-12-24T16:00:00Z", 97600.0),          # Thu 11:00 AM ET
            pt("2026-12-24T21:30:00Z", 97600.0),          # Thu 4:30 PM ET, after the early close
            pt("2026-12-25T16:00:00Z", 97600.0),          # Christmas
            pt("2026-12-26T16:00:00Z", 97600.0),          # Saturday
            pt("2026-12-28T15:00:00Z", 97640.0),          # Mon 10:00 AM ET
        ], "markers": [], "baseline": 100000.0}
        model = run_model("ALL", chart, "2026-12-28T15:00:00Z")
        stamps = [p["t"] for p in model["line"] if not p.get("synthetic")]
        self.assertEqual(stamps, [
            1798128000000,  # 2026-12-24 16:00 UTC
            1798470000000,  # 2026-12-28 15:00 UTC
        ])
        self.assertTrue(all(abs(p["eq"] - 96847.48) > 1 for p in model["line"]))

    def test_one_day_window_keeps_the_prior_session_and_drops_the_night(self):
        chart = {"points": [
            pt("2026-12-23T18:00:00Z", 97700.0),  # Wed 1:00 PM ET
            pt("2026-12-23T22:00:00Z", 97700.0),  # Wed 5:00 PM ET
            pt("2026-12-24T03:00:00Z", 97700.0),  # Wed 10:00 PM ET
            pt("2026-12-24T15:00:00Z", 97620.0),  # Thu 10:00 AM ET
            pt("2026-12-24T17:00:00Z", 97550.0),  # Thu 12:00 PM ET
        ], "markers": []}
        model = run_model("1D", chart, "2026-12-24T17:00:00Z")
        eqs = [p["eq"] for p in model["line"] if not p.get("synthetic")]
        self.assertEqual(eqs, [97700.0, 97620.0, 97550.0])
        self.assertGreaterEqual(model["startT"], 1798048800000)  # Wed 1:00 PM ET

    def test_fill_hole_that_snaps_back_is_omitted_and_a_real_loss_stays(self):
        hole = {"points": [
            pt("2026-12-24T16:39:45Z", 97559.90, cash=29957.98, deployed=67601.93),
            pt("2026-12-24T16:39:53Z", 96847.48, cash=29957.98, deployed=66889.50),
            pt("2026-12-24T16:40:04Z", 97541.99, cash=30672.94, deployed=66869.05),
        ], "markers": []}
        kept = run_model("1H", hole, "2026-12-24T16:40:04Z")
        self.assertEqual([p["eq"] for p in kept["line"]], [97559.90, 97541.99])

        real = {"points": [
            pt("2026-12-24T16:39:45Z", 97559.90, cash=29957.98, deployed=67601.93),
            pt("2026-12-24T16:39:53Z", 96847.48, cash=29957.98, deployed=66889.50),
            pt("2026-12-24T16:40:04Z", 96850.00, cash=29957.98, deployed=66892.02),
        ], "markers": []}
        stayed = run_model("1H", real, "2026-12-24T16:40:04Z")
        self.assertEqual([p["eq"] for p in stayed["line"]], [97559.90, 96847.48, 96850.00])

        flatten = {"points": [
            pt("2026-12-24T17:51:15Z", 97437.67, cash=44274.24, deployed=53163.43),
            pt("2026-12-24T17:51:25Z", 96649.78, cash=50141.62, deployed=46508.16),
            pt("2026-12-24T17:51:35Z", 97439.55, cash=97439.55, deployed=0.0),
        ], "markers": []}
        flat_kept = run_model("1H", flatten, "2026-12-24T17:51:35Z")
        self.assertEqual([p["eq"] for p in flat_kept["line"]], [97437.67, 97439.55])

        flatten_loss = {"points": [
            pt("2026-12-24T17:51:15Z", 97437.67, cash=44274.24, deployed=53163.43),
            pt("2026-12-24T17:51:25Z", 96649.78, cash=50141.62, deployed=46508.16),
            pt("2026-12-24T17:51:35Z", 96660.00, cash=96660.00, deployed=0.0),
        ], "markers": []}
        stayed_flat = run_model("1H", flatten_loss, "2026-12-24T17:51:35Z")
        self.assertEqual([p["eq"] for p in stayed_flat["line"]], [97437.67, 96649.78, 96660.00])

    def test_after_the_close_one_hour_shows_the_last_session_hour(self):
        chart = {"points": [
            pt("2026-12-23T19:30:00Z", 97600.0),  # Wed 2:30 PM ET
            pt("2026-12-23T20:15:00Z", 97640.0),  # Wed 3:15 PM ET
            pt("2026-12-23T20:50:00Z", 97610.0),  # Wed 3:50 PM ET
            pt("2026-12-24T02:00:00Z", 97610.0),  # Wed 9:00 PM ET
        ], "markers": []}
        model = run_model("1H", chart, "2026-12-24T02:00:00Z")
        eqs = [p["eq"] for p in model["line"] if not p.get("synthetic")]
        self.assertEqual(eqs, [97640.0, 97610.0])


if __name__ == "__main__":
    unittest.main()
