"""Round trips have to make money on a cover, not treat the short sale as a long."""
import unittest
from datetime import datetime, timedelta, timezone

from stats import round_trips

T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


def fill(symbol, side, qty, price, minutes=0):
    return {"symbol": symbol, "side": side, "qty": qty, "price": price,
            "time": T0 + timedelta(minutes=minutes)}


class StatsTests(unittest.TestCase):
    def test_long_round_trip_unchanged(self):
        trades = round_trips([fill("SPY", "buy", 10, 100), fill("SPY", "sell", 10, 110, 60)])
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["side"], "long")
        self.assertAlmostEqual(trades[0]["pnl"], 100)
        self.assertAlmostEqual(trades[0]["pnl_pct"], 10)
        self.assertAlmostEqual(trades[0]["minutes"], 60)

    def test_short_cover_profits_when_price_falls(self):
        trades = round_trips([fill("NVDA", "sell", 5, 200), fill("NVDA", "buy", 5, 190, 30)])
        self.assertEqual(trades[0]["side"], "short")
        self.assertAlmostEqual(trades[0]["pnl"], 50)
        self.assertAlmostEqual(trades[0]["pnl_pct"], 5)
        self.assertEqual(trades[0]["entry"], 200)
        self.assertEqual(trades[0]["exit"], 190)

    def test_short_loses_when_price_rises(self):
        trades = round_trips([fill("TSLA", "sell", 5, 200), fill("TSLA", "buy", 5, 210, 15)])
        self.assertAlmostEqual(trades[0]["pnl"], -50)
        self.assertAlmostEqual(trades[0]["pnl_pct"], -5)

    def test_open_short_is_not_a_closed_trade(self):
        self.assertEqual(round_trips([fill("AMD", "sell", 8, 150)]), [])

    def test_partial_cover(self):
        trades = round_trips([fill("QQQ", "sell", 10, 100), fill("QQQ", "buy", 4, 90, 10)])
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["qty"], 4)
        self.assertAlmostEqual(trades[0]["pnl"], 40)
        self.assertEqual(trades[0]["side"], "short")


if __name__ == "__main__":
    unittest.main()
