"""Profit vaults, fixed $50k bases, and the one-time book rebuild."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as dashboard
import config
import setup_pnl
import virtual_books
from risk import shares_for
from test_virtual_books import FakeBroker, T0, T1, T2, acct, coin, fill, stock
from virtual_books import VirtualBooks, apply_basis, book_bases

FEE = config.CRYPTO_TAKER_FEE_PCT / 100


def fresh(env=None, equity=100_000.0):
    books = VirtualBooks(None, env=env or {})
    books.initialize(acct(equity), [], now=T0)
    return books


class BaseCapitalTests(unittest.TestCase):
    def test_default_base_is_fifty_thousand_each(self):
        self.assertEqual(book_bases(100_000, {}), (50_000, 50_000))
        self.assertEqual(book_bases(250_000, {}), (50_000, 50_000))

    def test_base_capital_env(self):
        self.assertEqual(book_bases(100_000, {"BOOK_BASE_CAPITAL": "40000"}), (40_000, 40_000))
        self.assertEqual(book_bases(100_000, {"BOOK_BASE_CAPITAL": ""}), (50_000, 50_000))

    def test_small_shortfall_still_funds_the_full_base(self):
        # A few dollars of fees between the Alpaca reset and the rebuild.
        self.assertEqual(book_bases(99_990, {}), (50_000, 50_000))

    def test_underfunded_account_splits_what_exists(self):
        self.assertEqual(book_bases(77_800, {}), (38_900, 38_900))

    def test_new_books_start_at_base_with_empty_vaults(self):
        views = fresh().views([], acct(100_000), now=T1)
        for name in ("stocks", "crypto"):
            b = views[name]
            self.assertEqual(b["base_capital"], 50_000)
            self.assertEqual(b["trading_equity"], 50_000)
            self.assertEqual(b["vault_balance"], 0)
            self.assertEqual(b["total"], 50_000)
            self.assertEqual(b["recent_sweeps"], [])
        self.assertEqual(views["combined"]["total"], 100_000)
        self.assertAlmostEqual(views["reconciliation"]["drift"], 0)


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.books = fresh()

    def view(self, positions=None, now=T1, account=None):
        return self.books.views(positions or [], account, now=now)

    def test_profit_above_base_is_swept(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 100, 103, when="2026-12-13T18:05:00Z"))
        v = self.view(account=acct(100_300))["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 300)
        self.assertAlmostEqual(v["trading_equity"], 50_000)
        self.assertAlmostEqual(v["cash"], 50_000)
        self.assertAlmostEqual(v["total"], 50_300)
        self.assertAlmostEqual(v["equity"], 50_300)
        self.assertAlmostEqual(v["realized_pnl"], 300)
        self.assertAlmostEqual(v["total_pnl"], 300)
        row = v["recent_sweeps"][0]
        self.assertEqual(row["book"], "stocks")
        self.assertEqual(row["symbol"], "AAPL")
        self.assertEqual(row["fill_id"], "2")
        self.assertEqual(row["ts"], "2026-12-13T18:05:00Z")
        self.assertAlmostEqual(row["amount"], 300)
        self.assertAlmostEqual(row["trade_pnl"], 300)
        self.assertAlmostEqual(row["vault_after"], 300)
        self.assertAlmostEqual(self.view(account=acct(100_300))["reconciliation"]["drift"], 0)
        self.assertAlmostEqual(self.view()["crypto"]["vault_balance"], 0)

    def test_entries_and_unrealized_gains_are_never_swept(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        v = self.view([stock("AAPL", 100, 100, 150)])["stocks"]
        self.assertAlmostEqual(v["unrealized_pnl"], 5_000)
        self.assertAlmostEqual(v["vault_balance"], 0)
        self.assertAlmostEqual(v["trading_equity"], 55_000)
        self.assertEqual(v["sweep_count"], 0)

    def test_loss_reduces_trading_and_is_not_refilled_from_the_vault(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 100, 105))   # +500 swept
        self.books.apply_fill(fill("3", "MSFT", "buy", 100, 100))
        self.books.apply_fill(fill("4", "MSFT", "sell", 100, 98))    # -200
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 500)
        self.assertAlmostEqual(v["trading_equity"], 49_800)
        self.assertAlmostEqual(v["realized_trading_equity"], 49_800)
        self.assertEqual(v["sweep_count"], 1)
        # The next winner first rebuilds the base; only the excess is swept.
        self.books.apply_fill(fill("5", "NVDA", "buy", 10, 100))
        self.books.apply_fill(fill("6", "NVDA", "sell", 10, 150))    # +500
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 800)
        self.assertAlmostEqual(v["trading_equity"], 50_000)
        self.assertAlmostEqual(v["recent_sweeps"][0]["amount"], 300)
        self.assertAlmostEqual(v["recent_sweeps"][0]["vault_after"], 800)
        self.assertAlmostEqual(v["total_pnl"], 800)

    def test_loss_only_never_touches_the_vault(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 100, 90))
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["trading_equity"], 49_000)
        self.assertAlmostEqual(v["vault_balance"], 0)

    def test_multiple_sweeps_are_each_recorded(self):
        for i, px in enumerate((101, 102, 103)):
            self.books.apply_fill(fill(f"b{i}", "AAPL", "buy", 10, 100))
            self.books.apply_fill(fill(f"s{i}", "AAPL", "sell", 10, px))
        v = self.view()["stocks"]
        self.assertEqual(v["sweep_count"], 3)
        self.assertEqual([r["amount"] for r in v["recent_sweeps"]], [30, 20, 10])
        self.assertEqual([r["vault_after"] for r in v["recent_sweeps"]], [60, 30, 10])
        self.assertAlmostEqual(v["swept_total"], 60)

    def test_partial_closes(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 40, 110))     # +400 on the closed part
        v = self.view([stock("AAPL", 60, 100, 90)])["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 400)
        self.assertAlmostEqual(v["unrealized_pnl"], -600)               # not netted into the sweep
        self.books.apply_fill(fill("3", "AAPL", "sell", 60, 95))      # -300
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 400)
        self.assertAlmostEqual(v["trading_equity"], 49_700)
        self.assertAlmostEqual(v["total_pnl"], 100)

    def test_scale_in_uses_average_cost(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 10, 100))
        self.books.apply_fill(fill("2", "AAPL", "buy", 10, 110))
        self.books.apply_fill(fill("3", "AAPL", "sell", 20, 106))     # avg 105 -> +20
        self.assertAlmostEqual(self.view()["stocks"]["vault_balance"], 20)

    def test_short_cover_profit_is_swept(self):
        self.books.apply_fill(fill("1", "TSLA", "sell_short", 10, 300))
        self.books.apply_fill(fill("2", "TSLA", "buy", 10, 290))
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 100)
        self.assertAlmostEqual(v["trading_equity"], 50_000)

    def test_crypto_sweep_is_net_of_fees(self):
        self.books.apply_fill(fill("1", "BTC/USD", "buy", 0.1, 50_000))
        held = 0.1 * (1 - FEE)                                          # buy fee is paid in coin
        self.books.apply_fill(fill("2", "BTCUSD", "sell", held, 52_000))
        expected = held * 52_000 * (1 - FEE) - 5_000
        v = self.view()["crypto"]
        self.assertGreater(expected, 0)
        self.assertAlmostEqual(v["vault_balance"], int(expected * 100) / 100, places=2)
        self.assertAlmostEqual(v["trading_equity"], 50_000, delta=0.011)
        self.assertAlmostEqual(v["total_pnl"], expected, places=6)
        self.assertAlmostEqual(self.view()["stocks"]["vault_balance"], 0)

    def test_crypto_fee_can_turn_a_tiny_win_into_no_sweep(self):
        self.books.apply_fill(fill("1", "ETH/USD", "buy", 1, 2_000))
        self.books.apply_fill(fill("2", "ETH/USD", "sell", 1 - FEE, 2_000 * (1 + FEE / 2)))
        v = self.view()["crypto"]
        self.assertAlmostEqual(v["vault_balance"], 0)
        self.assertLess(v["trading_equity"], 50_000)

    def test_crypto_oversized_sell_does_not_open_a_short_basis(self):
        basis = {}
        apply_basis(basis, "BTC/USD", "buy", 1, 100, 0, "crypto")
        pnl = apply_basis(basis, "BTC/USD", "sell", 1, 110, 0, "crypto")
        self.assertIsNotNone(pnl)
        self.assertNotIn("BTC/USD", basis)

    def test_close_without_basis_is_not_swept(self):
        self.books.apply_fill(fill("1", "AAPL", "sell", 10, 100))
        v = self.view()["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 0)
        self.assertEqual(self.books.state["books"]["stocks"]["unknown_closes"], 1)

    def test_pre_split_position_sweeps_only_the_post_split_gain(self):
        books = VirtualBooks(None, env={})
        books.initialize(acct(100_000), [stock("AAPL", 10, 80, 100)], now=T0)
        books.apply_fill(fill("1", "AAPL", "sell", 10, 110))
        self.assertAlmostEqual(books.views([], None, now=T1)["stocks"]["vault_balance"], 100)


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.books = fresh()
        self.books.apply_fill(fill("1", "AAPL", "buy", 1_000, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 1_000, 120))   # +20,000 to the vault
        self.real = acct(120_000, cash=120_000, bp=240_000)

    def test_vault_never_sizes_a_trade(self):
        scoped = self.books.scope_account("stocks", self.real, [], now=T1)
        self.assertAlmostEqual(scoped["equity"], 50_000)
        self.assertAlmostEqual(scoped["cash"], 50_000)
        self.assertAlmostEqual(scoped["vault_balance"], 20_000)
        self.assertEqual(shares_for(100, 99, scoped), int(50_000 * config.MAX_POSITION_PCT / 100 // 100))
        self.assertAlmostEqual(scoped["buying_power"], 240_000 * 50_000 / 120_000)

    def test_crypto_book_is_unaffected_by_the_stock_vault(self):
        scoped = self.books.scope_account("crypto", self.real, [], now=T1)
        self.assertAlmostEqual(scoped["equity"], 50_000)
        self.assertAlmostEqual(scoped["non_marginable_buying_power"], 50_000)

    def test_sweep_is_not_a_daily_loss(self):
        scoped = self.books.scope_account("stocks", self.real, [], now=T1)
        self.assertAlmostEqual(scoped["day_pnl"], 20_000)
        self.assertAlmostEqual(scoped["day_pnl_pct"], 40)
        self.assertAlmostEqual(scoped["start_of_day_equity"], 50_000)

    def test_daily_loss_percent_uses_trading_capital(self):
        nxt = self.books.views([], None, now=T2)                       # day rolls with 20k vaulted
        self.assertAlmostEqual(nxt["stocks"]["trading_day_start_equity"], 50_000)
        self.books.apply_fill(fill("3", "AAPL", "buy", 100, 100, when="2026-12-14T15:10:00Z"))
        self.books.apply_fill(fill("4", "AAPL", "sell", 100, 75, when="2026-12-14T15:20:00Z"))
        scoped = self.books.scope_account("stocks", self.real, [], now=T2)
        self.assertAlmostEqual(scoped["day_pnl"], -2_500)
        self.assertAlmostEqual(scoped["day_pnl_pct"], -5)               # of 50k trading, not 70k
        self.assertAlmostEqual(scoped["equity"], 47_500)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "books.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_vault_sweeps_and_basis_survive_a_restart(self):
        broker = FakeBroker(acct(100_000), fills=[fill("1", "AAPL", "buy", 100, 100),
                                                  fill("2", "AAPL", "sell", 50, 110)])
        first = VirtualBooks(self.path, env={})
        first.refresh(broker, now=T0)
        first.sync_fills(broker, force=True)
        again = VirtualBooks(self.path, env={})
        v = again.views([stock("AAPL", 50, 100, 100)], None, now=T1)["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 500)
        self.assertEqual(v["recent_sweeps"][0]["fill_id"], "2")
        again.apply_fill(fill("3", "AAPL", "sell", 50, 104))           # basis 100 survived
        self.assertAlmostEqual(again.views([], None, now=T1)["stocks"]["vault_balance"], 700)
        with open(self.path) as handle:
            stored = json.load(handle)["books"]["stocks"]
        self.assertIn("vault", stored)
        self.assertIn("sweeps", stored)

    def test_version_one_file_migrates_without_touching_money(self):
        legacy = {"version": 1, "initialized_at": "2026-12-13T16:00:00+00:00",
                  "alpaca_equity_at_start": 77_800, "allocation_gap": 0, "fill_cursor": None,
                  "seen": [], "books": {}}
        for name in ("stocks", "crypto"):
            legacy["books"][name] = {"starting_equity": 38_900, "cash": 38_900, "opening_deployed": 0,
                                     "over_allocated": False, "carry": {}, "fills": 0, "fees": 0.0,
                                     "day": "2026-12-13", "day_start_equity": 38_900,
                                     "day_start_realized": 0.0}
        legacy["books"]["crypto"]["cash"] = 38_900 - 5_000
        with open(self.path, "w") as handle:
            json.dump(legacy, handle)
        books = VirtualBooks(self.path, env={})
        held = [coin("ETH/USD", 2.5, 2_000, 2_100)]
        broker = FakeBroker(acct(77_800), held)
        v = books.refresh(broker, now=T1)
        self.assertAlmostEqual(v["crypto"]["trading_equity"], 38_900 + 250)
        self.assertAlmostEqual(v["crypto"]["vault_balance"], 0)
        self.assertEqual(v["crypto"]["base_capital"], 38_900)
        books.apply_fill(fill("x", "ETH/USD", "sell", 2.5, 2_200, when="2026-12-13T19:00:00Z"))
        expected = 2.5 * 200 - 2.5 * 2_200 * FEE
        self.assertAlmostEqual(books.views([], None, now=T1)["crypto"]["vault_balance"],
                               int(expected * 100) / 100, places=2)


class ResetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "books.json")
        self.hist = os.path.join(self.tmp.name, "virtual_books_history.json")
        self.setup_calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, env):
        books = VirtualBooks(self.path, env=env)
        books._reset_setup_pnl = lambda stamp, held: self.setup_calls.append((stamp, held)) or "archived"
        return books

    def old_books(self):
        """The pre-reset state: $77.8k split, a profitable trade, a crypto long."""
        books = self.make({})
        broker = FakeBroker(acct(77_800), [coin("BTC/USD", 0.1, 50_000, 50_000)])
        books.refresh(broker, now=T0)
        books.apply_fill(fill("1", "AAPL", "buy", 10, 100))
        books.apply_fill(fill("2", "AAPL", "sell", 10, 120))
        books.views(broker.positions(), broker.account(), now=T0 + timedelta(minutes=5))
        books.save()
        books.history.save()
        return books

    def test_token_rebuilds_once_at_exactly_fifty_k(self):
        self.old_books()
        env = {"VIRTUAL_BOOKS_RESET_TOKEN": "alpaca-reset-2026-12-13"}
        books = self.make(env)
        broker = FakeBroker(acct(100_000, account_number="PA-NEW"))
        v = books.refresh(broker, now=T1)
        for name in ("stocks", "crypto"):
            self.assertEqual(v[name]["base_capital"], 50_000)
            self.assertEqual(v[name]["trading_equity"], 50_000)
            self.assertEqual(v[name]["vault_balance"], 0)
            self.assertEqual(v[name]["open_positions"], 0)
            self.assertEqual(v[name]["sweep_count"], 0)
            chart = books.chart(name)
            self.assertEqual(chart["points"][0]["equity"], 50_000)
            self.assertEqual(chart["baseline"], 50_000)
            self.assertEqual(chart["markers"], [])
            self.assertIsNotNone(chart["reset_at"])
        recon = v["reconciliation"]
        self.assertAlmostEqual(recon["drift"], 0)
        self.assertAlmostEqual(recon["allocation_gap"], 0)
        self.assertEqual(recon["last_reset"]["token"], "alpaca-reset-2026-12-13")
        self.assertEqual(recon["last_reset"]["previous_books"]["stocks"]["vault"], 200)
        self.assertEqual(len(self.setup_calls), 1)
        archived = [f for f in os.listdir(self.tmp.name) if ".pre-reset-" in f]
        self.assertEqual(len(archived), 2)                              # books + history
        initialized = books.state["initialized_at"]
        # Same process, same token: nothing happens.
        self.assertFalse(books.maybe_reset(broker.account(), [], now=T2))
        # Restart with the same token: nothing happens.
        again = self.make(env)
        again.refresh(broker, now=T2)
        self.assertEqual(again.state["initialized_at"], initialized)
        self.assertEqual(len(again.state["resets"]), 1)
        self.assertEqual(len(self.setup_calls), 1)

    def test_normal_restart_without_token_never_rebuilds(self):
        old = self.old_books()
        started = old.state["initialized_at"]
        books = self.make({})
        v = books.refresh(FakeBroker(acct(100_000, account_number="PA-NEW")), now=T1)
        self.assertEqual(books.state["initialized_at"], started)
        self.assertEqual(v["stocks"]["base_capital"], 38_900)
        self.assertAlmostEqual(v["stocks"]["vault_balance"], 200)
        self.assertEqual(self.setup_calls, [])

    def test_account_change_is_flagged_but_not_acted_on(self):
        books = self.make({})
        books.refresh(FakeBroker(acct(100_000, account_number="PA-OLD")), now=T0)
        v = books.refresh(FakeBroker(acct(100_000, account_number="PA-NEW")), now=T1)
        self.assertTrue(v["reconciliation"]["account_changed"])
        self.assertEqual(books.state["account_id"], "PA-OLD")

    def test_token_waits_until_the_account_can_fund_the_books(self):
        self.old_books()
        env = {"VIRTUAL_BOOKS_RESET_TOKEN": "r1"}
        books = self.make(env)
        before = books.state["initialized_at"]
        v = books.refresh(FakeBroker(acct(77_800)), now=T1)              # reset not done yet
        self.assertEqual(books.state["initialized_at"], before)
        self.assertIn("waiting", v["reconciliation"]["reset_pending"]["reason"])
        self.assertFalse(books.maybe_reset({}, [], now=T1))             # Alpaca did not answer
        self.assertIn("did not report", books.reset_pending["reason"])
        v = books.refresh(FakeBroker(acct(99_995)), now=T2)              # now it can
        self.assertEqual(v["stocks"]["trading_equity"], 50_000)
        self.assertIsNone(v["reconciliation"]["reset_pending"])
        self.assertEqual(len(self.setup_calls), 1)

    def test_fresh_install_with_token_does_not_rebuild_later(self):
        env = {"VIRTUAL_BOOKS_RESET_TOKEN": "r1"}
        books = self.make(env)
        books.refresh(FakeBroker(acct(100_000)), now=T0)
        self.assertEqual(books.state["reset_token"], "r1")
        again = self.make(env)
        again.refresh(FakeBroker(acct(100_000)), now=T1)
        self.assertEqual(again.state["resets"], [])
        self.assertEqual(self.setup_calls, [])

    def test_a_new_token_rebuilds_again_exactly_once(self):
        books = self.make({"VIRTUAL_BOOKS_RESET_TOKEN": "r1"})
        books.refresh(FakeBroker(acct(100_000)), now=T0)
        books = self.make({"VIRTUAL_BOOKS_RESET_TOKEN": "r2"})
        books.refresh(FakeBroker(acct(100_000)), now=T1)
        books.refresh(FakeBroker(acct(100_000)), now=T2)
        self.assertEqual(len(books.state["resets"]), 1)
        self.assertEqual(books.state["reset_token"], "r2")

    def test_fills_from_before_the_rebuild_are_ignored(self):
        self.old_books()
        broker = FakeBroker(acct(100_000), fills=[fill("old", "AAPL", "buy", 10, 100)])
        books = self.make({"VIRTUAL_BOOKS_RESET_TOKEN": "r1"})
        v = books.refresh(broker, now=T1)
        books.sync_fills(broker, force=True)
        self.assertAlmostEqual(books.views([], None, now=T1)["stocks"]["cash"], 50_000)
        self.assertEqual(books.state["seen"], [])

    def test_positions_still_open_at_the_rebuild_stay_inside_their_base(self):
        self.old_books()
        held = [coin("BTC/USD", 0.1, 50_000, 51_000)]
        books = self.make({"VIRTUAL_BOOKS_RESET_TOKEN": "r1"})
        v = books.refresh(FakeBroker(acct(100_000, cash=100_000 - 5_100), held), now=T1)
        self.assertAlmostEqual(v["crypto"]["trading_equity"], 50_000)
        self.assertAlmostEqual(v["crypto"]["deployed"], 5_100)
        self.assertEqual(self.setup_calls[0][1], {"crypto:BTC/USD"})


class SetupLedgerResetTests(unittest.TestCase):
    def test_reset_ledger_archives_and_keeps_held_lots(self):
        saved = setup_pnl._LEDGER
        tmp = tempfile.TemporaryDirectory()
        try:
            path = os.path.join(tmp.name, "setup_pnl.json")
            ledger = setup_pnl.configure_ledger(path)
            ledger.opens = {"crypto:BTC/USD": {"setup": "momentum"}, "stock:AAPL": {"setup": "vwap"}}
            ledger.trades = [{"symbol": "AAPL", "pnl": 10}]
            ledger.save()
            archived = setup_pnl.reset_ledger("20261213T190000Z", keep={"crypto:BTC/USD"})
            self.assertTrue(archived.endswith("setup_pnl.pre-reset-20261213T190000Z.json"))
            with open(archived) as handle:
                self.assertEqual(len(json.load(handle)["trades"]), 1)
            with open(path) as handle:
                fresh_file = json.load(handle)
            self.assertEqual(fresh_file["trades"], [])
            self.assertEqual(list(fresh_file["opens"]), ["crypto:BTC/USD"])
        finally:
            setup_pnl._LEDGER = saved
            tmp.cleanup()


class DashboardVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        virtual_books.configure_books(os.path.join(self.tmp.name, "books.json"), env={})
        self.client = dashboard.app.test_client()
        self.broker = dashboard.broker
        names = ("clock", "account", "positions", "filled_orders", "portfolio_history", "fill_activities")
        self.saved = {n: self.broker.__dict__.get(n) for n in names}
        self.password = dashboard.PASSWORD
        self.trader = dashboard.crypto_status.get("trader")
        dashboard.PASSWORD = ""
        dashboard.crypto_status["trader"] = None
        now = datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)
        self.broker.clock = lambda: {"is_open": False, "now": now.isoformat(),
                                     "next_open": now.isoformat(), "next_close": now.isoformat()}
        self.equity = 100_000
        self.broker.account = lambda: acct(self.equity)
        self.broker.positions = lambda: []
        self.broker.filled_orders = lambda days=30: []
        self.broker.portfolio_history = lambda *a, **k: []
        self.fills = []
        self.broker.fill_activities = lambda after=None, page_token=None, page_size=100: list(self.fills)

    def tearDown(self):
        for name, fn in self.saved.items():
            if fn is None:
                self.broker.__dict__.pop(name, None)
            else:
                setattr(self.broker, name, fn)
        dashboard.PASSWORD = self.password
        dashboard.crypto_status["trader"] = self.trader
        virtual_books.configure_books(None)
        self.tmp.cleanup()

    def test_state_shows_vaults_and_combined_totals(self):
        self.client.get("/api/state")
        books = virtual_books.get_books()
        books.apply_fill(fill("1", "AAPL", "buy", 10, 100, when=datetime.now(timezone.utc).isoformat()))
        books.apply_fill(fill("2", "AAPL", "sell", 10, 130, when=datetime.now(timezone.utc).isoformat()))
        self.equity = 100_300
        body = self.client.get("/api/state").get_json()["books"]
        for name in ("stocks", "crypto"):
            for key in ("base_capital", "trading_equity", "vault_balance", "total", "recent_sweeps"):
                self.assertIn(key, body[name])
        self.assertAlmostEqual(body["stocks"]["vault_balance"], 300)
        self.assertAlmostEqual(body["stocks"]["trading_equity"], 50_000)
        self.assertAlmostEqual(body["stocks"]["total"], 50_300)
        self.assertEqual(body["stocks"]["recent_sweeps"][0]["symbol"], "AAPL")
        self.assertAlmostEqual(body["combined"]["vault_balance"], 300)
        self.assertAlmostEqual(body["combined"]["total"], 100_300)
        self.assertAlmostEqual(body["combined"]["base_capital"], 100_000)
        self.assertAlmostEqual(body["reconciliation"]["drift"], 0)
        self.assertAlmostEqual(body["reconciliation"]["combined_vault"], 300)
        self.assertEqual(body["stocks"]["chart"]["baseline"], 50_000)

    def test_dashboard_shows_the_vault_on_each_card(self):
        page = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page) as handle:
            html = handle.read()
        self.assertIn("Profit vault", html)
        self.assertIn("Recent vault sweeps", html)
        self.assertIn("vault_balance", html)
        self.assertIn("trading_equity", html)


if __name__ == "__main__":
    unittest.main()
