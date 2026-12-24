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


if __name__ == "__main__":
    unittest.main()
