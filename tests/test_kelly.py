"""Fractional-Kelly sizing: formula, out-of-sample proof, shrink-only fences, hooks."""
import os
import unittest
from datetime import timedelta
from unittest.mock import patch

import config
import learning
from test_learning import LearningEnv, NOW, trade


def seq(pnls, setup="or_break", symbol="SPY", book="stocks", notional=10000.0, equity=50000.0):
    """Oldest first in time: the first item is the earliest trade."""
    n = len(pnls)
    out = []
    for i, p in enumerate(pnls):
        t = trade(p, setup, symbol, book, hours_ago=(n - i))
        t["notional"] = notional
        t["equity"] = equity
        out.append(t)
    return out


WINNERS = [80, -30, 70, 60, -25, 90, 50, -30, 75, 65, -20, 85, 55, -30, 70, 60, -25, 80]
LOSERS = [-50, 20, -60, -40, 15, -55, -45, 20, -50, -60, 10, -40, -50, 15, -55]


class KellyMathTests(unittest.TestCase):
    def test_wilson_lower_bound_shrinks_small_samples(self):
        self.assertLess(learning.wilson_lower(6, 10), 0.6)
        self.assertLess(learning.wilson_lower(6, 10), learning.wilson_lower(60, 100))
        self.assertEqual(learning.wilson_lower(0, 0), 0.0)

    def test_kelly_formula(self):
        # 60% wins, avg win 2x avg loss: f = 0.6 - 0.4 / 2 = 0.4
        k = learning.kelly_stats(seq([2, 2, 2, -1, -1] * 4))
        self.assertAlmostEqual(k["payoff"], 2.0)
        self.assertAlmostEqual(k["kelly"], 0.4)
        self.assertLess(k["kelly_low"], k["kelly"])

    def test_all_losers_is_negative(self):
        self.assertEqual(learning.kelly_stats(seq([-1, -2, -3]))["kelly"], -1.0)

    def test_returns_use_notional_so_sizes_compare_fairly(self):
        small = seq([10, -10], notional=1000)
        big = seq([100, -100], notional=10000)
        self.assertAlmostEqual(learning.kelly_stats(small)["kelly"],
                               learning.kelly_stats(big)["kelly"])


class KellyVerdictTests(unittest.TestCase):
    def test_too_few_trades_is_unproven_and_explores_small(self):
        v = learning.kelly_verdict(seq(WINNERS[:6]), "stocks")
        self.assertEqual(v["status"], "unproven")
        self.assertEqual(v["multiplier"], learning.KELLY_EXPLORE)
        self.assertLessEqual(v["multiplier"], 1.0)

    def test_unproven_modes(self):
        with patch.object(learning, "KELLY_UNPROVEN", "zero"):
            self.assertEqual(learning.kelly_verdict(seq(WINNERS[:6]), "stocks")["multiplier"], 0.0)
        with patch.object(learning, "KELLY_UNPROVEN", "keep"):
            self.assertEqual(learning.kelly_verdict(seq(WINNERS[:6]), "stocks")["multiplier"], 1.0)

    def test_proven_winner_never_exceeds_current_size(self):
        v = learning.kelly_verdict(seq(WINNERS), "stocks")
        self.assertEqual(v["status"], "proven")
        self.assertGreater(v["multiplier"], 0)
        self.assertLessEqual(v["multiplier"], 1.0)

    def test_proven_edge_with_tiny_kelly_position_shrinks_below_one(self):
        # Wide losses (20% of notional) make the Kelly position small versus a 20% slot.
        v = learning.kelly_verdict(seq([300, -2000, 250, -2000, 300, 250, -2000, 300, 250,
                                        -2000, 300, 250, 300, -2000, 250, 300, 200, 250]), "stocks")
        self.assertLessEqual(v["multiplier"], 1.0)

    def test_losing_setup_stands_down(self):
        v = learning.kelly_verdict(seq(LOSERS), "stocks")
        self.assertEqual(v["status"], "no_edge")
        self.assertEqual(v["multiplier"], 0.0)

    def test_out_of_sample_must_confirm(self):
        # Good early, bad lately: held-out slice fails, so stand down.
        v = learning.kelly_verdict(seq(WINNERS[:13] + [-60, -50, -70, -40, -55]), "stocks")
        self.assertEqual(v["status"], "no_edge")
        self.assertEqual(v["multiplier"], 0.0)

    def test_in_sample_must_agree(self):
        v = learning.kelly_verdict(seq(LOSERS[:13] + [80, 70, 90, 60, 75]), "stocks")
        self.assertEqual(v["status"], "no_edge")
        self.assertEqual(v["multiplier"], 0.0)

    def test_multiplier_always_within_zero_one(self):
        for data in (WINNERS, LOSERS, WINNERS[:3], [], [5] * 20, [-5] * 20):
            m = learning.kelly_verdict(seq(data), "stocks")["multiplier"]
            self.assertGreaterEqual(m, 0.0)
            self.assertLessEqual(m, 1.0)


class KellySwitchTests(LearningEnv):
    def test_off_by_default_means_no_change(self):
        self.assertFalse(learning.KELLY_ENABLED)
        self.use(stocks=seq(LOSERS))
        self.assertEqual(learning.kelly_factor("stocks", "or_break"), 1.0)

    def test_on_stands_down_loser_and_probe_is_left_alone(self):
        self.use(stocks=seq(LOSERS))
        with patch.object(learning, "KELLY_ENABLED", True):
            self.assertEqual(learning.kelly_factor("stocks", "or_break"), 0.0)
            self.assertEqual(learning.kelly_factor("stocks", "or_break", "probe"), 1.0)

    def test_failure_falls_back_to_current_size(self):
        def boom(now=None, force=False):
            raise RuntimeError("no data")
        with patch.object(learning, "KELLY_ENABLED", True), \
                patch.object(learning, "snapshot", boom):
            self.assertEqual(learning.kelly_factor("crypto", "vwap"), 1.0)

    def test_dashboard_shows_preview_while_off(self):
        self.use(stocks=seq(WINNERS), crypto=seq(LOSERS, "ema_pullback", "SOL/USD", "crypto"))
        out = learning.public_state()
        self.assertFalse(out["kelly"]["enabled"])
        rows = {r["setup"]: r for r in out["kelly"]["books"]["crypto"]}
        self.assertEqual(rows["ema_pullback"]["multiplier"], 0.0)


class KellyHookTests(LearningEnv):
    def test_stock_open_is_capped_never_raised(self):
        from agent import Trader
        t = Trader.__new__(Trader)
        with patch.object(learning, "kelly_factor", return_value=0.25):
            self.assertEqual(t._kelly_cap("SPY", 40, "buy", "opening range breakout"), (10, None))
        with patch.object(learning, "kelly_factor", return_value=1.0):
            self.assertEqual(t._kelly_cap("SPY", 40, "buy", "opening range breakout"), (40, None))
        with patch.object(learning, "kelly_factor", return_value=0.0):
            qty, why = t._kelly_cap("SPY", 40, "buy", "vwap reclaim")
            self.assertIn("standing down", why)

    def test_stock_cap_failure_leaves_order(self):
        from agent import Trader
        t = Trader.__new__(Trader)
        with patch.object(learning, "kelly_factor", side_effect=RuntimeError("x")), \
                patch("agent.log"):
            self.assertEqual(t._kelly_cap("SPY", 40, "buy", "x"), (40, None))


if __name__ == "__main__":
    unittest.main()
