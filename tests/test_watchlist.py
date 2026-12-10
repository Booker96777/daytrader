"""Watchlist parsing. The env var is optional; the default is the liquid names."""
import os
import unittest

import config
from config import parse_watchlist

DEFAULT = ["SPY", "QQQ", "IWM", "AAPL", "NVDA", "MSFT", "TSLA", "AMD"]


class WatchlistTests(unittest.TestCase):
    def test_default_constant(self):
        self.assertEqual(config.DEFAULT_WATCHLIST, "SPY,QQQ,IWM,AAPL,NVDA,MSFT,TSLA,AMD")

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
