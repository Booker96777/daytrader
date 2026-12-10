"""Loose setups, near-misses, and the faster 1-minute signals."""
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from market import ema_series, signals_for, summarize

ET = ZoneInfo("America/New_York")

LOOSE = {
    "allow_near": True, "near_pct": 0.3, "near_size": 0.5, "momentum_bars": 5,
    "min_rvol": 0, "min_rvol_near": 0, "opening_range_minutes": 5,
    "extension_full": 1.0, "extension_near": 0.6, "gap_min_pct": 0.15, "gap_window_minutes": 45,
}
STRICT = dict(LOOSE, allow_near=False, min_rvol=1.0, opening_range_minutes=30,
              extension_full=2.0, gap_min_pct=0.4, momentum_bars=15)


def bar(when, o, h, l, c, v=1000):
    return {"t": when, "o": o, "h": h, "l": l, "c": c, "v": v}


def at(day, hour, minute):
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


class SignalTests(unittest.TestCase):
    def test_ema_series_seeds_with_the_simple_average(self):
        # period 3, k = 0.5. Seed 2, then 4 → 3, then 5 → 4.
        self.assertEqual(ema_series([1, 2, 3, 4, 5], 3), [2, 3, 4])

    def test_five_minute_opening_range_break_and_near_miss(self):
        bars = [bar(at(10, 9, 30), 9.5, 10, 9, 9.5)]
        bars.append(bar(at(10, 9, 36), 9.9, 9.99, 9.9, 9.98))
        now = at(10, 9, 36)
        summary = summarize(bars, None, now=now, opening_range_minutes=5)
        self.assertTrue(summary["or_complete"])
        self.assertEqual(summary["or_high"], 10)
        near = [s for s in signals_for("SPY", bars, summary, LOOSE, now) if s["setup"] == "or_break"]
        self.assertEqual(len(near), 1)
        self.assertEqual(near[0]["quality"], "near")
        self.assertEqual(near[0]["side"], "long")
        self.assertEqual(near[0]["size_factor"], 0.5)
        strict_or = [s for s in signals_for("SPY", bars, summary, dict(STRICT, opening_range_minutes=5), now)
                     if s["setup"] == "or_break"]
        self.assertEqual(strict_or, [])

        bars[-1] = bar(at(10, 9, 36), 10.1, 10.4, 10.05, 10.3)
        summary = summarize(bars, None, now=now, opening_range_minutes=5)
        full = [s for s in signals_for("SPY", bars, summary, LOOSE, now)
                if s["setup"] == "or_break" and s["side"] == "long"]
        self.assertEqual(full[0]["quality"], "full")
        self.assertEqual(full[0]["size_factor"], 1)
        self.assertLess(full[0]["stop"], 10.3)

    def test_momentum_break_of_prior_bars(self):
        start = at(10, 10, 0)
        bars = [bar(start + timedelta(minutes=i), 10, 10.05, 9.95, 10) for i in range(5)]
        bars.append(bar(start + timedelta(minutes=5), 10.2, 10.4, 10.15, 10.35))
        now = start + timedelta(minutes=5)
        summary = summarize(bars, None, now=now, opening_range_minutes=5)
        found = [s for s in signals_for("QQQ", bars, summary, LOOSE, now)
                 if s["setup"] == "momentum" and s["side"] == "long"]
        self.assertEqual(found[0]["quality"], "full")
        self.assertIn("5-bar", found[0]["why"])

    def test_ema_cross_and_gap_and_go(self):
        flat = [bar(at(10, 10, i), 100, 100.2, 99.8, 100) for i in range(30)]
        flat.append(bar(at(10, 10, 30), 108, 110, 107, 110))
        now = at(10, 10, 30)
        summary = summarize(flat, None, now=now, opening_range_minutes=5)
        names = {s["setup"] for s in signals_for("NVDA", flat, summary, LOOSE, now)}
        self.assertIn("ema_cross", names)

        gap_bars = [
            bar(at(9, 15, 0), 100, 101, 99, 100),
            bar(at(10, 9, 30), 102, 103, 101.8, 102.6),
        ]
        now = at(10, 9, 40)
        summary = summarize(gap_bars, None, now=now, opening_range_minutes=5)
        self.assertAlmostEqual(summary["gap_pct"], 2.0, places=1)
        go = [s for s in signals_for("TSLA", gap_bars, summary, LOOSE, now) if s["setup"] == "gap_go"]
        self.assertEqual(go[0]["side"], "long")
        self.assertEqual(go[0]["quality"], "full")

        fade_bars = [gap_bars[0], bar(at(10, 9, 31), 102, 102.2, 100.5, 101)]
        summary = summarize(fade_bars, None, now=at(10, 9, 31), opening_range_minutes=5)
        fade = [s for s in signals_for("TSLA", fade_bars, summary, LOOSE, at(10, 9, 31))
                if s["setup"] == "gap_fade"]
        self.assertEqual(fade[0]["side"], "short")


if __name__ == "__main__":
    unittest.main()
