import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import app as dashboard
import config
import virtual_books
from agent import Trader
from crypto_agent import CryptoTrader
from crypto_risk import CryptoRisk, crypto_qty_for
from risk import RiskManager, shares_for
from virtual_books import VirtualBooks, starting_allocation

T0 = datetime(2026, 12, 13, 17, 0, tzinfo=timezone.utc)   # 12:00 ET Sunday
T1 = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)   # 15:00 ET same day
T2 = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)   # 10:00 ET next day


def acct(equity=100_000.0, cash=None, bp=None, day_pnl=0.0, **extra):
    out = {"equity": equity, "cash": equity if cash is None else cash,
           "buying_power": (equity * 2) if bp is None else bp,
           "daytrading_buying_power": equity * 4, "multiplier": 2,
           "non_marginable_buying_power": equity if cash is None else cash,
           "day_pnl": day_pnl, "day_pnl_pct": day_pnl / equity * 100 if equity else 0,
           "shorting_enabled": True}
    out.update(extra)
    return out


def stock(symbol, qty, entry, price, side="long"):
    signed = -abs(qty) if side == "short" else abs(qty)
    value = price * abs(qty) * (-1 if side == "short" else 1)
    pnl = (price - entry) * signed
    return {"symbol": symbol, "qty": signed, "side": side, "asset_class": "us_equity",
            "avg_entry": entry, "price": price, "market_value": value,
            "unrealized_pnl": pnl, "unrealized_pnl_pct": 0}


def coin(symbol, qty, entry, price):
    return {"symbol": symbol.replace("/", ""), "qty": qty, "side": "long", "asset_class": "crypto",
            "avg_entry": entry, "price": price, "market_value": qty * price,
            "unrealized_pnl": (price - entry) * qty, "unrealized_pnl_pct": 0}


def fill(fid, symbol, side, qty, price, when="2026-12-13T18:00:00Z"):
    return {"id": fid, "symbol": symbol, "side": side, "qty": qty, "price": price, "time": when}


class FakeBroker:
    def __init__(self, account=None, positions=None, fills=None):
        self._account = account or acct()
        self._positions = positions or []
        self.fills = list(fills or [])

    def account(self):
        return dict(self._account)

    def positions(self):
        return [dict(p) for p in self._positions]

    def fill_activities(self, after=None, page_token=None, page_size=100):
        if page_token is None:
            return list(self.fills)
        ids = [f["id"] for f in self.fills]
        return self.fills[ids.index(page_token) + 1:] if page_token in ids else []


class AllocationTests(unittest.TestCase):
    def test_default_is_a_fifty_fifty_split(self):
        self.assertEqual(starting_allocation(77_800, {}), (38_900, 38_900))

    def test_percent_overrides(self):
        self.assertEqual(starting_allocation(100_000, {"STOCK_ALLOCATION_PCT": "70"}), (70_000, 30_000))
        self.assertEqual(starting_allocation(100_000, {"CRYPTO_ALLOCATION_PCT": "25"}), (75_000, 25_000))

    def test_dollar_overrides(self):
        env = {"STOCK_STARTING_EQUITY": "60000", "CRYPTO_STARTING_EQUITY": "15,000"}
        self.assertEqual(starting_allocation(100_000, env), (60_000, 15_000))
        self.assertEqual(starting_allocation(100_000, {"CRYPTO_STARTING_EQUITY": "$20000"}), (80_000, 20_000))


class InitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "books.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_flat_account_splits_evenly(self):
        books = VirtualBooks(self.path, env={})
        views = books.refresh(FakeBroker(acct(100_000)), now=T0)
        for name in ("stocks", "crypto"):
            self.assertAlmostEqual(views[name]["equity"], 50_000)
            self.assertAlmostEqual(views[name]["cash"], 50_000)
            self.assertAlmostEqual(views[name]["deployed"], 0)
            self.assertAlmostEqual(views[name]["total_pnl"], 0)
        self.assertAlmostEqual(views["reconciliation"]["drift"], 0)

    def test_open_positions_stay_with_their_book(self):
        positions = [coin("BTC/USD", 0.2, 48_190, 47_637), coin("ETH/USD", 6.3, 1_472, 1_456),
                     stock("AAPL", 10, 200, 210)]
        deployed_crypto = 0.2 * 47_637 + 6.3 * 1_456
        broker = FakeBroker(acct(77_802.23, cash=77_802.23 - deployed_crypto - 2_100), positions)
        books = VirtualBooks(self.path, env={})
        views = books.refresh(broker, now=T0)
        half = 77_802.23 / 2
        self.assertAlmostEqual(views["crypto"]["cash"], half - deployed_crypto)
        self.assertAlmostEqual(views["crypto"]["deployed"], deployed_crypto)
        self.assertAlmostEqual(views["crypto"]["equity"], half)
        self.assertAlmostEqual(views["stocks"]["cash"], half - 2_100)
        self.assertAlmostEqual(views["stocks"]["equity"], half)
        # P&L before the split is not charged to either book.
        self.assertAlmostEqual(views["crypto"]["unrealized_pnl"], 0)
        self.assertAlmostEqual(views["crypto"]["realized_pnl"], 0)
        self.assertAlmostEqual(views["reconciliation"]["combined_virtual_equity"], 77_802.23)
        self.assertAlmostEqual(views["reconciliation"]["drift"], 0)
        self.assertEqual(views["crypto"]["open_positions"], 2)
        self.assertEqual(views["stocks"]["open_positions"], 1)

    def test_open_value_over_allocation_is_flagged_and_not_spendable(self):
        positions = [coin("BTC/USD", 1, 60_000, 60_000)]
        books = VirtualBooks(None, env={})
        views = books.refresh(FakeBroker(acct(100_000, cash=40_000), positions), now=T0)
        self.assertAlmostEqual(views["crypto"]["cash"], -10_000)
        self.assertTrue(views["crypto"]["over_allocated"])
        scoped = books.scope_account("crypto", acct(100_000, cash=40_000), positions, now=T0)
        self.assertEqual(scoped["cash"], 0)
        self.assertEqual(scoped["non_marginable_buying_power"], 0)

    def test_env_overrides_apply_at_first_init(self):
        books = VirtualBooks(self.path, env={"STOCK_STARTING_EQUITY": "30000",
                                              "CRYPTO_STARTING_EQUITY": "20000"})
        views = books.refresh(FakeBroker(acct(77_800)), now=T0)
        self.assertAlmostEqual(views["stocks"]["starting_equity"], 30_000)
        self.assertAlmostEqual(views["crypto"]["starting_equity"], 20_000)
        recon = views["reconciliation"]
        self.assertAlmostEqual(recon["allocation_gap"], 50_000 - 77_800)
        self.assertAlmostEqual(recon["unexplained_drift"], 0)

    def test_state_survives_a_restart(self):
        broker = FakeBroker(acct(100_000), fills=[fill("f1", "AAPL", "buy", 10, 100)])
        first = VirtualBooks(self.path, env={})
        first.refresh(broker, now=T0)
        again = VirtualBooks(self.path, env={"STOCK_ALLOCATION_PCT": "90"})
        self.assertTrue(again.initialized)
        broker._positions = [stock("AAPL", 10, 100, 100)]
        views = again.views(broker.positions(), broker.account(), now=T0)
        self.assertAlmostEqual(views["stocks"]["starting_equity"], 50_000)
        self.assertAlmostEqual(views["stocks"]["cash"], 49_000)
        with open(self.path) as handle:
            self.assertEqual(json.load(handle)["fill_cursor"], "f1")
        # The same fill is not booked twice after the restart.
        again.sync_fills(broker, force=True)
        self.assertAlmostEqual(again.state["books"]["stocks"]["cash"], 49_000)


class FillTests(unittest.TestCase):
    def setUp(self):
        self.books = VirtualBooks(None, env={})
        self.books.initialize(acct(100_000), [], now=T0)

    def test_stock_round_trip_only_moves_the_stock_book(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 100, 103))
        views = self.books.views([], acct(100_300), now=T1)
        self.assertAlmostEqual(views["stocks"]["realized_pnl"], 300)
        self.assertAlmostEqual(views["stocks"]["equity"], 50_300)
        self.assertAlmostEqual(views["crypto"]["equity"], 50_000)
        self.assertAlmostEqual(views["crypto"]["realized_pnl"], 0)
        self.assertAlmostEqual(views["reconciliation"]["drift"], 0)

    def test_short_round_trip(self):
        self.books.apply_fill(fill("1", "TSLA", "sell_short", 10, 300))
        self.books.apply_fill(fill("2", "TSLA", "buy", 10, 290))
        views = self.books.views([], None, now=T1)
        self.assertAlmostEqual(views["stocks"]["realized_pnl"], 100)

    def test_crypto_stop_out_only_moves_the_crypto_book(self):
        fee_pct = config.CRYPTO_TAKER_FEE_PCT / 100
        self.books.apply_fill(fill("1", "BTC/USD", "buy", 0.1, 50_000))
        held = [coin("BTC/USD", 0.1, 50_000, 49_000)]
        views = self.books.views(held, None, now=T1)
        self.assertAlmostEqual(views["crypto"]["deployed"], 4_900)
        self.assertAlmostEqual(views["crypto"]["unrealized_pnl"], -100)
        self.assertAlmostEqual(views["crypto"]["realized_pnl"], 0)
        self.books.apply_fill(fill("2", "BTCUSD", "sell", 0.1, 49_000))
        views = self.books.views([], None, now=T1)
        fee = 4_900 * fee_pct
        self.assertAlmostEqual(views["crypto"]["realized_pnl"], -100 - fee)
        self.assertAlmostEqual(views["crypto"]["fees"], fee)
        self.assertAlmostEqual(views["stocks"]["equity"], 50_000)
        self.assertAlmostEqual(views["stocks"]["realized_pnl"], 0)

    def test_duplicates_and_fills_from_before_the_split_are_ignored(self):
        self.assertTrue(self.books.apply_fill(fill("1", "AAPL", "buy", 1, 100)))
        self.assertFalse(self.books.apply_fill(fill("1", "AAPL", "buy", 1, 100)))
        self.assertFalse(self.books.apply_fill(
            fill("0", "AAPL", "buy", 1, 100, when="2026-12-12T15:00:00Z")))
        self.assertAlmostEqual(self.books.state["books"]["stocks"]["cash"], 49_900)

    def test_pre_split_position_closed_later_books_only_post_split_move(self):
        books = VirtualBooks(None, env={})
        books.initialize(acct(100_000), [coin("ETH/USD", 10, 2_000, 1_500)], now=T0)
        # Price recovers to 1,600 and the engine sells.
        mid = books.views([coin("ETH/USD", 10, 2_000, 1_600)], None, now=T1)
        self.assertAlmostEqual(mid["crypto"]["unrealized_pnl"], 1_000)
        books.apply_fill(fill("s", "ETH/USD", "sell", 10, 1_600))
        done = books.views([], None, now=T1)
        fee = 16_000 * config.CRYPTO_TAKER_FEE_PCT / 100
        self.assertAlmostEqual(done["crypto"]["realized_pnl"], 1_000 - fee)
        self.assertAlmostEqual(done["crypto"]["unrealized_pnl"], 0)


class DayRolloverTests(unittest.TestCase):
    def test_day_start_equity_anchors_on_each_et_day(self):
        books = VirtualBooks(None, env={})
        books.initialize(acct(100_000), [], now=T0)
        books.apply_fill(fill("1", "AAPL", "buy", 10, 100))
        books.apply_fill(fill("2", "AAPL", "sell", 10, 110))
        same_day = books.views([], None, now=T1)
        self.assertAlmostEqual(same_day["stocks"]["day_pnl"], 100)
        self.assertAlmostEqual(same_day["stocks"]["day_realized_pnl"], 100)
        next_day = books.views([], None, now=T2)
        self.assertAlmostEqual(next_day["stocks"]["day_start_equity"], 50_100)
        self.assertAlmostEqual(next_day["stocks"]["day_pnl"], 0)
        self.assertAlmostEqual(next_day["stocks"]["day_realized_pnl"], 0)
        self.assertAlmostEqual(next_day["stocks"]["total_pnl"], 100)
        self.assertEqual(next_day["stocks"]["day"], "2026-12-14")
        books.apply_fill(fill("3", "AAPL", "buy", 10, 100, when="2026-12-14T15:30:00Z"))
        books.apply_fill(fill("4", "AAPL", "sell", 10, 95, when="2026-12-14T16:00:00Z"))
        later = books.views([], None, now=T2)
        self.assertAlmostEqual(later["stocks"]["day_pnl"], -50)
        self.assertAlmostEqual(later["stocks"]["day_pnl_pct"], -50 / 50_100 * 100)

    def test_utc_midnight_is_not_an_et_rollover(self):
        books = VirtualBooks(None, env={})
        books.initialize(acct(100_000), [], now=T0)
        books.apply_fill(fill("1", "AAPL", "sell_short", 1, 100))
        late = datetime(2026, 12, 14, 2, 0, tzinfo=timezone.utc)  # 21:00 ET Dec 13
        books.apply_fill(fill("2", "AAPL", "buy", 1, 90))
        self.assertAlmostEqual(books.views([], None, now=late)["stocks"]["day_pnl"], 10)


class ScopingTests(unittest.TestCase):
    def setUp(self):
        self.books = VirtualBooks(None, env={})
        self.real = acct(100_000, cash=100_000, bp=200_000)
        self.books.initialize(self.real, [], now=T0)

    def test_scoped_account_uses_book_money_and_never_exceeds_alpaca(self):
        stocks = self.books.scope_account("stocks", self.real, [], now=T1)
        self.assertAlmostEqual(stocks["equity"], 50_000)
        self.assertAlmostEqual(stocks["buying_power"], 100_000)
        self.assertAlmostEqual(stocks["daytrading_buying_power"], 200_000)
        self.assertAlmostEqual(stocks["alpaca_equity"], 100_000)
        crypto = self.books.scope_account("crypto", self.real, [], now=T1)
        self.assertAlmostEqual(crypto["equity"], 50_000)
        self.assertAlmostEqual(crypto["cash"], 50_000)
        self.assertAlmostEqual(crypto["non_marginable_buying_power"], 50_000)
        # Alpaca really has less cash than the book: the real number wins.
        tight = dict(self.real, cash=10_000, non_marginable_buying_power=10_000, buying_power=10_000)
        crypto = self.books.scope_account("crypto", tight, [], now=T1)
        self.assertAlmostEqual(crypto["non_marginable_buying_power"], 10_000)
        self.assertAlmostEqual(crypto["buying_power"], 10_000)

    def test_stock_sizing_follows_the_stock_book(self):
        scoped = self.books.scope_account("stocks", self.real, [], now=T1)
        whole = shares_for(100, 99, self.real)
        mine = shares_for(100, 99, scoped)
        self.assertEqual(mine, int(50_000 * config.MAX_POSITION_PCT / 100 // 100))
        self.assertLess(mine, whole)

    def test_crypto_sizing_follows_the_crypto_book(self):
        scoped = self.books.scope_account("crypto", self.real, [], now=T1)
        whole = crypto_qty_for(100, 98, self.real)
        mine = crypto_qty_for(100, 98, scoped)
        self.assertGreater(mine, 0)
        self.assertLess(mine, whole)

    def test_gross_exposure_is_capped_by_the_book(self):
        scoped = self.books.scope_account("stocks", self.real, [], now=T1)
        cap = 50_000 * config.MAX_GROSS_EXPOSURE_PCT / 100
        held = [stock("MSFT", 1, cap - 1_000, cap - 1_000)]
        with patch.object(config, "WATCHLIST", ["AAPL", "MSFT"]), \
                patch.object(config, "MAX_POSITION_PCT", 1000), \
                patch.object(config, "MAX_OPEN_POSITIONS", 10):
            why = RiskManager().check_order("AAPL", 20, "buy", 100, scoped, held, stop=99.5)
        self.assertIn("Gross exposure", why or "")

    def test_daily_loss_halt_is_per_book(self):
        self.books.apply_fill(fill("1", "AAPL", "buy", 1_000, 100))
        self.books.apply_fill(fill("2", "AAPL", "sell", 1_000, 97))  # -3,000 on 50,000 = -6%
        real = acct(97_000, cash=97_000)
        stocks = self.books.scope_account("stocks", real, [], now=T1)
        crypto = self.books.scope_account("crypto", real, [], now=T1)
        self.assertAlmostEqual(stocks["day_pnl_pct"], -6)
        self.assertAlmostEqual(crypto["day_pnl_pct"], 0)
        with patch.object(config, "DAILY_LOSS_LIMIT_PCT", 5):
            self.assertIsNotNone(RiskManager().check_daily_loss(stocks))
            self.assertIsNone(RiskManager().check_daily_loss(crypto))

    def test_pdt_uses_the_real_account(self):
        small = VirtualBooks(None, env={"STOCK_STARTING_EQUITY": "10000"})
        small.initialize(self.real, [], now=T0)
        scoped = small.scope_account("stocks", dict(self.real, daytrade_count=5), [], now=T1)
        self.assertAlmostEqual(scoped["equity"], 10_000)
        self.assertIsNone(RiskManager()._pdt_block(scoped))

    def test_crypto_halt_percent_uses_the_book_basis(self):
        risk = CryptoRisk()
        risk.new_day(T1.date(), [])
        risk.check_daily_loss([], 100_000, [], basis_equity=50_000)
        _halted, pnl, pct = risk.check_daily_loss([], 98_000, [], basis_equity=50_000)
        self.assertAlmostEqual(pnl, -2_000)
        self.assertAlmostEqual(pct, -4)


class EngineTests(unittest.TestCase):
    def test_trader_scopes_account_to_the_stock_book(self):
        broker = FakeBroker(acct(100_000), [coin("BTC/USD", 0.1, 50_000, 50_000)])
        books = VirtualBooks(None, env={})
        trader = Trader(broker=broker, client=object(), books=books)
        scoped = trader._account()
        self.assertEqual(scoped["book"], "stocks")
        self.assertAlmostEqual(scoped["equity"], 50_000)
        self.assertEqual(trader._stock_positions(broker.positions()), [])

    def test_engines_without_books_keep_the_whole_account(self):
        class Plain:
            def account(self):
                return acct(100_000)
        self.assertIsNone(virtual_books.books_for(Plain()))
        trader = Trader(broker=Plain(), client=object())
        self.assertAlmostEqual(trader._account()["equity"], 100_000)

    def test_crypto_trader_scopes_account_to_the_crypto_book(self):
        broker = FakeBroker(acct(100_000), [])
        books = VirtualBooks(None, env={"CRYPTO_ALLOCATION_PCT": "20"})
        trader = CryptoTrader(broker, risk=CryptoRisk(), books=books)
        scoped = trader._scoped_account(broker.account(), [], T1)
        self.assertEqual(scoped["book"], "crypto")
        self.assertAlmostEqual(scoped["equity"], 20_000)
        self.assertAlmostEqual(scoped["cash"], 20_000)

    def test_disabled_flag(self):
        self.assertFalse(virtual_books.enabled({"VIRTUAL_BOOKS_ENABLED": "0"}))
        self.assertTrue(virtual_books.enabled({}))


class DashboardBooksTests(unittest.TestCase):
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
        self.positions = [coin("BTC/USD", 0.2, 48_000, 47_500), stock("AAPL", 10, 100, 110)]
        self.broker.account = lambda: acct(80_000, cash=80_000 - 9_500 - 1_100)
        self.broker.positions = lambda: [dict(p) for p in self.positions]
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

    def test_state_returns_both_books_and_reconciliation(self):
        body = self.client.get("/api/state").get_json()
        for key in ("account", "positions", "crypto", "exposure", "setup_pnl", "limits"):
            self.assertIn(key, body)
        books = body["books"]
        self.assertAlmostEqual(books["stocks"]["equity"], 40_000)
        self.assertAlmostEqual(books["stocks"]["deployed"], 1_100)
        self.assertAlmostEqual(books["stocks"]["cash"], 38_900)
        self.assertAlmostEqual(books["crypto"]["equity"], 40_000)
        self.assertAlmostEqual(books["crypto"]["deployed"], 9_500)
        self.assertAlmostEqual(books["crypto"]["cash"], 30_500)
        self.assertEqual([p["symbol"] for p in books["crypto"]["positions"]], ["BTC/USD"])
        self.assertEqual([p["symbol"] for p in books["stocks"]["positions"]], ["AAPL"])
        self.assertEqual(books["stocks"]["status"], "off")
        recon = books["reconciliation"]
        self.assertAlmostEqual(recon["combined_virtual_equity"], 80_000)
        self.assertAlmostEqual(recon["alpaca_equity"], 80_000)
        self.assertAlmostEqual(recon["drift"], 0)
        for field in ("starting_equity", "equity", "cash", "deployed", "realized_pnl",
                      "day_realized_pnl", "unrealized_pnl", "total_pnl", "total_pnl_pct",
                      "day_pnl", "day_pnl_pct", "day_start_equity"):
            self.assertIn(field, books["stocks"])
            self.assertIn(field, books["crypto"])

    def test_dashboard_page_renders_the_stocks_book_only(self):
        page = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page) as handle:
            html = handle.read()
        self.assertIn("STOCKS PAPER BALANCE", html)
        # Booker, Dec 18: crypto removed from the dashboard.
        self.assertNotIn("CRYPTO PAPER BALANCE", html)
        self.assertNotIn('id="bookCrypto"', html)
        self.assertIn("renderBooks", html)
        self.assertIn(".books { display: grid; grid-template-columns: 1fr;", html)


if __name__ == "__main__":
    unittest.main()
