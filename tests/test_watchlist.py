"""Watchlist parsing. The env var is optional; the default is the liquid names."""
import os
import unittest
from datetime import time

import config
from config import parse_watchlist, resolve_settings

DEFAULT = ["SPY", "QQQ", "IWM", "AAPL", "NVDA", "MSFT", "TSLA", "AMD",
           "META", "AMZN", "GOOGL", "NFLX", "COIN", "PLTR", "SMCI", "MARA",
           "SOXL", "TQQQ", "ARM", "AVGO"]
CONSERVATIVE = ["SPY", "QQQ", "IWM", "AAPL", "NVDA", "MSFT", "TSLA", "AMD"]


class WatchlistTests(unittest.TestCase):
    def test_default_constant(self):
        self.assertEqual(config.DEFAULT_WATCHLIST.split(","), DEFAULT)
        self.assertEqual(len(DEFAULT), 20)
        self.assertEqual(config.CONSERVATIVE_WATCHLIST.split(","), CONSERVATIVE)

    def test_high_is_the_default_profile(self):
        settings = resolve_settings({})
        self.assertEqual(settings["aggression"], "high")
        self.assertEqual(settings["max_position_pct"], 25)
        self.assertEqual(settings["max_open_positions"], 8)
        self.assertEqual(settings["max_gross_exposure_pct"], 150)
        self.assertEqual(settings["daily_loss_limit_pct"], 5)
        self.assertEqual(settings["max_trades_per_day"], 30)
        self.assertEqual(settings["cycle_minutes"], 1)
        self.assertEqual(settings["opening_range_minutes"], 5)
        self.assertTrue(settings["fallback"])
        self.assertTrue(settings["reenter_when_flat"])
        self.assertEqual(settings["watchlist"], DEFAULT)
        self.assertTrue(settings["signals"]["allow_near"])
        self.assertEqual(settings["signals"]["momentum_bars"], 5)
        # The default used to stay the string "10:30" and crash every declined cycle.
        self.assertIsInstance(settings["fallback_time"], time)
        self.assertEqual(settings["fallback_time"], time(10, 30))

    def test_low_restores_the_conservative_book(self):
        settings = resolve_settings({"AGGRESSION": "low"})
        self.assertEqual(settings["max_position_pct"], 10)
        self.assertEqual(settings["max_open_positions"], 4)
        self.assertEqual(settings["max_gross_exposure_pct"], 40)
        self.assertEqual(settings["daily_loss_limit_pct"], 2)
        self.assertEqual(settings["max_trades_per_day"], 20)
        self.assertEqual(settings["cycle_minutes"], 5)
        self.assertEqual(settings["opening_range_minutes"], 30)
        self.assertFalse(settings["fallback"])
        self.assertFalse(settings["signals"]["allow_near"])
        self.assertEqual(settings["watchlist"], CONSERVATIVE)

    def test_explicit_env_overrides_the_profile(self):
        settings = resolve_settings({
            "AGGRESSION": "high", "MAX_POSITION_PCT": "12", "CYCLE_MINUTES": "3",
            "WATCHLIST": "spy, qqq", "OPENING_RANGE_MINUTES": "10", "FALLBACK_TIME": "11:00",
        })
        self.assertEqual(settings["max_position_pct"], 12)
        self.assertEqual(settings["cycle_minutes"], 3)
        self.assertEqual(settings["max_open_positions"], 8)
        self.assertEqual(settings["watchlist"], ["SPY", "QQQ"])
        self.assertEqual(settings["opening_range_minutes"], 10)
        self.assertEqual(settings["fallback_time"].hour, 11)

    def test_unknown_aggression_falls_back_to_high(self):
        self.assertEqual(resolve_settings({"AGGRESSION": "yolo"})["aggression"], "high")

    def test_normal_sits_between_the_two(self):
        settings = resolve_settings({"AGGRESSION": "normal"})
        self.assertEqual(settings["max_position_pct"], 15)
        self.assertEqual(settings["max_gross_exposure_pct"], 80)
        self.assertEqual(settings["cycle_minutes"], 2)
        self.assertEqual(settings["opening_range_minutes"], 15)
        self.assertTrue(settings["fallback"])
        self.assertFalse(settings["reenter_when_flat"])

    def test_none_uses_default(self):
        self.assertEqual(parse_watchlist(None), DEFAULT)

    def test_unset_env_uses_default(self):
        old = os.environ.pop("WATCHLIST", None)
        try:
            self.assertIsNone(os.getenv("WATCHLIST"))
            self.assertEqual(parse_watchlist(os.getenv("WATCHLIST")), DEFAULT)
        finally:
            if old is not None:
                os.environ["WATCHLIST"] = old

    def test_comma_separated_is_trimmed_and_uppercased(self):
        self.assertEqual(parse_watchlist(" spy, qqq ,iwm "), ["SPY", "QQQ", "IWM"])

    def test_blank_entries_are_dropped(self):
        self.assertEqual(parse_watchlist("SPY,, QQQ,"), ["SPY", "QQQ"])

    def test_empty_string_is_an_empty_list(self):
        self.assertEqual(parse_watchlist(""), [])

    def test_configured_env_value(self):
        old = os.environ.get("WATCHLIST")
        os.environ["WATCHLIST"] = "dia, xlf"
        try:
            self.assertEqual(parse_watchlist(os.getenv("WATCHLIST")), ["DIA", "XLF"])
        finally:
            if old is None:
                os.environ.pop("WATCHLIST", None)
            else:
                os.environ["WATCHLIST"] = old


if __name__ == "__main__":
    unittest.main()
