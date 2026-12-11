"""VWAP and the opening range are computed from regular-hours bars only."""
import unittest
from datetime import datetime, time
from zoneinfo import ZoneInfo

from market import _clock_time, format_snapshot, opening_range, summarize, vwap

ET = ZoneInfo("America/New_York")


def bar(when, o, h, l, c, v=100):
    return {"t": when, "o": o, "h": h, "l": l, "c": c, "v": v}


class MarketTests(unittest.TestCase):
    def test_vwap_weights_typical_price_by_volume(self):
        bars = [
            bar(datetime(2026, 12, 10, 9, 30, tzinfo=ET), 8, 10, 8, 9, 100),
            bar(datetime(2026, 12, 10, 9, 35, tzinfo=ET), 10, 12, 10, 11, 300),
        ]
        # typical prices 9 and 11 → (9*100 + 11*300) / 400 = 10.5
        self.assertAlmostEqual(vwap(bars), 10.5)

    def test_opening_range_stops_at_10(self):
        bars = [
            bar(datetime(2026, 12, 10, 9, 30, tzinfo=ET), 10, 11, 9, 10.5),
            bar(datetime(2026, 12, 10, 9, 55, tzinfo=ET), 10, 12, 8, 11),
            bar(datetime(2026, 12, 10, 10, 0, tzinfo=ET), 11, 20, 1, 15),
        ]
        high, low = opening_range(bars)
        self.assertEqual((high, low), (12, 8))
        # A 5-minute range keeps only the 9:30 bar.
        high5, low5 = opening_range(bars, minutes=5)
        self.assertEqual((high5, low5), (11, 9))

    def test_session_ignores_prior_day_and_premarket(self):
        bars = [
            bar(datetime(2026, 12, 9, 15, 0, tzinfo=ET), 1, 100, 1, 50, 10000),
            bar(datetime(2026, 12, 10, 8, 0, tzinfo=ET), 1, 50, 1, 40, 10000),
            bar(datetime(2026, 12, 10, 9, 30, tzinfo=ET), 8, 10, 8, 9, 100),
        ]
        info = summarize(bars, None, now=datetime(2026, 12, 10, 9, 40, tzinfo=ET))
        self.assertEqual(info["vwap"], 9)
        self.assertEqual(info["prior_high"], 100)
        self.assertEqual(info["prior_low"], 1)
        self.assertFalse(info["or_complete"])
        self.assertEqual(info["or_high"], 10)
        self.assertEqual(info["or_low"], 8)
        self.assertEqual(info["last"], 9)

    def test_extension_and_completed_range(self):
        bars = [bar(datetime(2026, 12, 10, 9, 30, tzinfo=ET), 8, 10, 8, 9, 100)]
        now = datetime(2026, 12, 10, 11, 0, tzinfo=ET)
        info = summarize(bars, {"bid": 11.9, "ask": 12.1}, now=now)
        self.assertEqual(info["last"], 12)
        self.assertEqual(info["vwap"], 9)
        self.assertEqual(info["extension_atr"], 1.5)
        self.assertTrue(info["or_complete"])
        self.assertAlmostEqual(info["vwap_dist_pct"], (12 / 9 - 1) * 100, places=2)

    def test_snapshot_line_marks_borrow(self):
        text = format_snapshot([{
            "symbol": "SPY", "last": 500, "change_pct": -1.2, "vwap": 505,
            "vwap_dist_pct": -0.99, "or_low": 498, "or_high": 506, "or_complete": True,
            "prior_low": 490, "prior_high": 510, "day_high": 507, "day_low": 497,
            "extension_atr": 2.2, "rel_volume": 1.4, "shortable": True,
            "closes": [501, 500],
        }])
        self.assertIn("SPY 500.00", text)
        self.assertIn("ETB", text)
        self.assertIn("OR 498.00-506.00 complete", text)
        self.assertIn("yday 490.00-510.00", text)
        self.assertIn("ext 2.2x", text)

    def test_naive_timestamps_are_rejected(self):
        with self.assertRaises(ValueError):
            opening_range([bar(datetime(2026, 12, 10, 9, 30), 1, 1, 1, 1)])

    def test_clock_comparisons_accept_text_and_iso_timestamps(self):
        self.assertLess(_clock_time(time(9, 30)), _clock_time("10:30"))
        self.assertLess(_clock_time("15:50"), _clock_time(time(16, 0)))
        # 14:30 UTC is 09:30 ET, inside a 5-minute opening range.
        high, low = opening_range(
            [bar("2026-12-10T14:30:00+00:00", 8, 10, 8, 9, 100)], minutes=5)
        self.assertEqual((high, low), (10, 8))


if __name__ == "__main__":
    unittest.main()
