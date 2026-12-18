"""Booker, Dec 18: stocks get 100% of the paper account once crypto is off."""
import unittest

from test_profit_vaults import fresh
from test_virtual_books import T1, acct, coin, fill


def prepared():
    books = fresh()
    # Stocks: +300 realized profit swept to the vault.
    books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
    books.apply_fill(fill("2", "AAPL", "sell", 100, 103, when="2026-12-13T18:05:00Z"))
    # Crypto: a loss, then flat.
    books.apply_fill(fill("3", "BTC/USD", "buy", 0.5, 40000, when="2026-12-13T18:10:00Z"))
    books.apply_fill(fill("4", "BTC/USD", "sell", 0.5, 38000, when="2026-12-13T18:20:00Z"))
    return books


ON = {"STOCKS_FULL_ALLOCATION_TOKEN": "stocks-100k", "CRYPTO_ENABLED": "false"}


class FullAllocationTests(unittest.TestCase):
    def test_moves_crypto_money_into_stocks_without_changing_stocks_pnl(self):
        books = prepared()
        before = books.views([], acct(99_000), now=T1)
        s0, c0 = before["stocks"], before["crypto"]
        books.env = dict(ON)
        self.assertTrue(books.maybe_allocate_all_to_stocks([], now=T1))
        after = books.views([], acct(99_000), now=T1)
        s1, c1 = after["stocks"], after["crypto"]
        self.assertAlmostEqual(s1["trading_equity"], s0["trading_equity"] + c0["trading_equity"])
        self.assertAlmostEqual(s1["vault_balance"], s0["vault_balance"])
        self.assertAlmostEqual(s1["total_pnl"], s0["total_pnl"])
        self.assertAlmostEqual(s1["day_pnl"], s0["day_pnl"])
        self.assertEqual(s1["base_capital"], 100_000)
        self.assertAlmostEqual(s1["realized_trading_equity"], s1["trading_equity"])
        self.assertAlmostEqual(c1["equity"], 0)
        self.assertAlmostEqual(after["combined"]["total"], before["combined"]["total"])
        self.assertAlmostEqual(after["reconciliation"]["unexplained_drift"],
                               before["reconciliation"]["unexplained_drift"])

    def test_runs_once_and_only_when_crypto_is_off_and_flat(self):
        books = prepared()
        books.env = {"STOCKS_FULL_ALLOCATION_TOKEN": "stocks-100k"}  # crypto still on
        self.assertFalse(books.maybe_allocate_all_to_stocks([], now=T1))
        books.env = dict(ON)
        self.assertFalse(books.maybe_allocate_all_to_stocks([coin("BTC/USD", 0.1, 40000, 40000)], now=T1))
        self.assertTrue(books.maybe_allocate_all_to_stocks([], now=T1))
        cash = books.views([], acct(99_000), now=T1)["stocks"]["cash"]
        books.maybe_allocate_all_to_stocks([], now=T1)  # at most the one-time realized fix
        self.assertFalse(books.maybe_allocate_all_to_stocks([], now=T1))
        self.assertAlmostEqual(books.views([], acct(99_000), now=T1)["stocks"]["cash"], cash)

    def test_profit_is_not_swept_until_trading_money_passes_the_new_base(self):
        books = prepared()
        books.env = dict(ON)
        books.maybe_allocate_all_to_stocks([], now=T1)
        v0 = books.views([], acct(99_000), now=T1)["stocks"]
        self.assertLess(v0["trading_equity"], 100_000)
        books.apply_fill(fill("5", "MSFT", "buy", 10, 100, when="2026-12-13T18:30:00Z"))
        books.apply_fill(fill("6", "MSFT", "sell", 10, 110, when="2026-12-13T18:40:00Z"))  # +100
        v1 = books.views([], acct(99_100), now=T1)["stocks"]
        self.assertAlmostEqual(v1["vault_balance"], v0["vault_balance"])
        self.assertAlmostEqual(v1["trading_equity"], v0["trading_equity"] + 100)


class RepairTests(unittest.TestCase):
    def test_repairs_realized_trading_equity_from_the_recorded_books(self):
        books = prepared()
        books.env = dict(ON)
        books.maybe_allocate_all_to_stocks([], now=T1)
        stocks = books.state["books"]["stocks"]
        good = stocks["realized_net"]
        stocks["realized_net"] = good - 50_000  # what the first version stored
        books.state.pop("stocks_full_allocation_realized_fixed", None)
        self.assertTrue(books.maybe_allocate_all_to_stocks([], now=T1))
        self.assertAlmostEqual(stocks["realized_net"], good)
        v = books.views([], acct(99_000), now=T1)["stocks"]
        self.assertAlmostEqual(v["realized_trading_equity"], v["trading_equity"])
        self.assertFalse(books.maybe_allocate_all_to_stocks([], now=T1))


if __name__ == "__main__":
    unittest.main()
