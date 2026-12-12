"""Per-setup ledger: fees, persistence, logs, and the dashboard payload."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as dashboard
from agent import Trader
from crypto_agent import CryptoTrader
from crypto_risk import CryptoRisk
from setup_pnl import (
    SetupLedger, canonical_exit, canonical_setup, compute_stats, configure_ledger,
    estimate_fee, group_stats, max_drawdown,
)

T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


def trade(pnl, r, setup, asset, when):
    return {"pnl": pnl, "r_multiple": r, "setup": setup, "asset_class": asset,
            "exit_time": when}


class StatsTests(unittest.TestCase):
    def test_expectancy_profit_factor_and_drawdown(self):
        rows = [
            trade(10, 1, "momentum", "stock", "1"),
            trade(-30, -1, "momentum", "stock", "2"),
            trade(5, 0.5, "vwap", "crypto", "3"),
        ]
        stats = compute_stats(rows)
        self.assertEqual(stats["trades"], 3)
        self.assertEqual(stats["wins"], 2)
        self.assertEqual(stats["losses"], 1)
        self.assertAlmostEqual(stats["win_rate"], 200 / 3)
        self.assertAlmostEqual(stats["avg_win"], 7.5)
        self.assertAlmostEqual(stats["avg_loss"], 30)
        self.assertAlmostEqual(stats["avg_r"], 0.5 / 3)
        self.assertAlmostEqual(stats["profit_factor"], 0.5)
        self.assertAlmostEqual(stats["expectancy"], -5)
        self.assertAlmostEqual(stats["net_pnl"], -15)
        self.assertAlmostEqual(stats["max_drawdown"], 30)
        self.assertAlmostEqual(max_drawdown([10, -30, 5]), 30)
        self.assertIsNone(compute_stats([trade(4, 1, "vwap", "crypto", "1")])["profit_factor"])
        grouped = group_stats(rows)
        found = {(row["setup"], row["asset_class"]): row for row in grouped["by_setup"]}
        self.assertEqual(found[("momentum", "stock")]["trades"], 2)
        self.assertEqual(found[("vwap", "crypto")]["asset_class"], "crypto")
        self.assertAlmostEqual(found[("momentum", "stock")]["net_pnl"], -20)

    def test_setup_and_exit_names(self):
        self.assertEqual(canonical_setup("or_break"), "or_break")
        self.assertEqual(canonical_setup(reason="fallback or_break (full): range"), "or_break")
        self.assertEqual(canonical_setup(reason="Opening-range breakout"), "or_break")
        self.assertEqual(canonical_setup(reason="VWAP reclaim"), "vwap")
        self.assertEqual(canonical_setup(reason="pullback to the fast EMA"), "ema_pullback")
        self.assertEqual(canonical_setup(reason="something else"), "unknown")
        self.assertEqual(canonical_exit("target hit"), "target")
        self.assertEqual(canonical_exit("stop"), "stop")
        self.assertEqual(canonical_exit("trail"), "trail")
        self.assertEqual(canonical_exit("end of day"), "eod")
        self.assertEqual(canonical_exit("crypto daily loss"), "halt")
        self.assertEqual(canonical_exit("manual kill switch"), "manual")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "pnl.json")
        self.ledger = SetupLedger(self.path)
        self.logs = []
        self.patch = patch("agent.log", lambda kind, **data: self.logs.append((kind, data)))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_stock_long_short_and_partial_close(self):
        self.ledger.record_open(
            symbol="spy", asset_class="stock", side="long", qty=10, entry=100,
            stop=98, target=103, reason="momentum break", opened_at=T0)
        partial = self.ledger.record_close(
            symbol="SPY", asset_class="stock", qty=4, exit_price=103, reason="target",
            closed_at=T0 + timedelta(minutes=20))
        self.assertEqual(partial["setup"], "momentum")
        self.assertEqual(partial["side"], "long")
        self.assertAlmostEqual(partial["pnl"], 12)
        self.assertEqual(partial["fees"], 0)
        self.assertAlmostEqual(partial["r_multiple"], 12 / (2 * 4))
        self.assertEqual(partial["exit_reason"], "target")
        self.assertAlmostEqual(self.ledger.opens["stock:SPY"]["qty"], 6)
        rest = self.ledger.record_close(
            symbol="SPY", asset_class="stock", exit_price=97, reason="stop",
            closed_at=T0 + timedelta(minutes=30))
        self.assertAlmostEqual(rest["pnl"], -18)
        self.assertNotIn("stock:SPY", self.ledger.opens)
        self.assertEqual(self.logs[0][0], "setup_pnl")
        self.assertEqual(self.logs[0][1]["setup"], "momentum")
        self.assertAlmostEqual(self.logs[-1][1]["net_pnl"], -6)

        self.ledger.record_open(
            symbol="NVDA", asset_class="stock", side="short", qty=5, entry=200,
            stop=205, reason="or_break", opened_at=T0)
        cover = self.ledger.record_close(
            symbol="NVDA", asset_class="stock", exit_price=190, reason="target")
        self.assertEqual(cover["side"], "short")
        self.assertAlmostEqual(cover["pnl"], 50)
        self.assertAlmostEqual(cover["r_multiple"], 50 / (5 * 5))

    def test_crypto_fee_matches_the_taker_round_trip(self):
        self.ledger.record_open(
            symbol="btcusd", asset_class="crypto", side="long", qty=0.2, entry=100,
            stop=98.5, setup="rolling_range", opened_at=T0)
        closed = self.ledger.record_close(
            symbol="BTC/USD", asset_class="crypto", exit_price=90, reason="stop")
        fee = estimate_fee("crypto", 100, 90, 0.2)
        self.assertAlmostEqual(closed["fees"], fee)
        self.assertGreater(fee, 0)
        self.assertAlmostEqual(closed["pnl"], (90 - 100) * 0.2 - fee)
        self.assertEqual(closed["setup"], "rolling_range")
        self.assertEqual(closed["asset_class"], "crypto")
        self.assertEqual(closed["symbol"], "BTC/USD")
        summary = self.ledger.summary()
        self.assertEqual(summary["by_setup"][0]["setup"], "rolling_range")
        self.assertEqual(summary["recent"][0]["exit_reason"], "stop")

    def test_reload_keeps_the_open_setup_and_the_closed_trades(self):
        self.ledger.record_open(
            symbol="AAPL", asset_class="stock", side="long", qty=2, entry=50,
            stop=48, setup="vwap", opened_at=T0)
        self.ledger.record_close(symbol="AAPL", asset_class="stock", exit_price=55, reason="target")
        self.ledger.record_open(
            symbol="ETH/USD", asset_class="crypto", side="long", qty=1, entry=20,
            stop=19, setup="momentum", opened_at=T0)
        again = SetupLedger(self.path)
        self.assertEqual(len(again.trades), 1)
        self.assertEqual(again.trades[0]["setup"], "vwap")
        self.assertEqual(again.opens["crypto:ETH/USD"]["setup"], "momentum")
        closed = again.record_close(symbol="ETH/USD", asset_class="crypto", exit_price=18, reason="stop")
        self.assertEqual(closed["setup"], "momentum")
        self.assertEqual(closed["exit_reason"], "stop")

    def test_summary_log_is_periodic(self):
        self.ledger.record_open(
            symbol="SPY", asset_class="stock", side="long", qty=1, entry=10,
            stop=9, setup="gap_go", opened_at=T0)
        self.ledger.record_close(symbol="SPY", asset_class="stock", exit_price=11, reason="target")
        self.assertTrue(self.ledger.log_summary_if_due(T0))
        self.assertFalse(self.ledger.log_summary_if_due(T0 + timedelta(minutes=1)))
        self.assertTrue(self.ledger.log_summary_if_due(T0 + timedelta(minutes=6)))
        kinds = [kind for kind, _data in self.logs]
        self.assertIn("setup_pnl_summary", kinds)


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = configure_ledger(os.path.join(self.tmp.name, "pnl.json"))
        self.logs = []
        self.patch = patch("agent.log", lambda kind, **data: self.logs.append((kind, data)))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_stock_round_trip_is_recorded_without_an_extra_order(self):
        class Book:
            def __init__(self):
                self.events = []
                self._positions = []
                self.account_state = {
                    "equity": 100_000, "buying_power": 200_000, "day_pnl": 0, "day_pnl_pct": 0,
                    "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
                    "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
                }

            def positions(self):
                return list(self._positions)

            def account(self):
                return dict(self.account_state)

            def quote(self, symbol):
                return {"bid": 100.0, "ask": 100.1}

            def market_order(self, symbol, qty, side, stop=None, intent="open"):
                self.events.append(("market", symbol, qty, side, stop, intent))
                return {"order_id": "1", "status": "accepted"}

            def close_position(self, symbol, qty=None):
                self.events.append(("close", symbol, qty))
                return {"order_id": "close", "status": "submitted"}

            def cancel_open_orders(self, symbol):
                self.events.append(("cancel", symbol))

        book = Book()
        trader = Trader(broker=book, client=object())
        with patch("config.WATCHLIST", ["SPY"]):
            opened = trader.place_order({
                "symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "target": 103,
                "reason": "momentum break of the prior high",
            })
            book._positions = [{
                "symbol": "SPY", "qty": 10, "side": "long", "avg_entry": 100.1,
                "price": 103, "market_value": 1030,
            }]
            closed = trader.place_order({
                "symbol": "SPY", "qty": 10, "side": "sell", "reason": "target",
            })
        self.assertTrue(opened["submitted"])
        self.assertTrue(closed["submitted"])
        self.assertEqual(book.events, [
            ("market", "SPY", 10, "buy", 99, "open"),
            ("close", "SPY", None),
        ])
        self.assertEqual(len(self.ledger.trades), 1)
        row = self.ledger.trades[0]
        self.assertEqual(row["setup"], "momentum")
        self.assertEqual(row["asset_class"], "stock")
        self.assertEqual(row["exit_reason"], "target")
        self.assertAlmostEqual(row["entry"], 100.1)
        self.assertAlmostEqual(row["exit"], 100.0)
        self.assertAlmostEqual(row["pnl"], -1)

    def test_crypto_stop_records_the_plan_setup(self):
        class Book:
            def __init__(self):
                self.events = []
                self.positions_state = [{
                    "symbol": "BTC/USD", "qty": 0.2, "side": "long", "asset_class": "crypto",
                    "avg_entry": 100, "price": 90, "market_value": 18, "unrealized_pnl": -2,
                }]

            def positions(self):
                return list(self.positions_state)

            def account(self):
                return {"equity": 100_000, "cash": 100_000, "buying_power": 100_000, "day_pnl": 0}

            def crypto_watchlist_snapshot(self, symbols, now=None):
                return []

            def close_crypto_position(self, symbol):
                self.events.append(("close", symbol))
                self.positions_state = []
                return {"closed": True}

            def crypto_asset_rules(self, symbol):
                return {"tradable": True, "min_notional": 1}

            def cancel_crypto_orders(self, symbol):
                self.events.append(("cancel", symbol))

            def crypto_stop_limit(self, symbol, qty, stop, limit):
                self.events.append(("stop", symbol))

        risk = CryptoRisk(state_path=None)
        risk.day = T0.date()
        risk.plans["BTC/USD"] = {
            "entry": 100, "stop": 95, "initial_stop": 95, "initial_risk": 5,
            "target": 120, "peak": 100, "qty": 0.2, "setup": "momentum",
        }
        trader = CryptoTrader(Book(), risk=risk)
        trader.cycle(T0)
        self.assertEqual(trader.broker.events[0][0], "close")
        self.assertEqual(len(self.ledger.trades), 1)
        row = self.ledger.trades[0]
        self.assertEqual(row["setup"], "momentum")
        self.assertEqual(row["asset_class"], "crypto")
        self.assertEqual(row["exit_reason"], "stop")
        self.assertAlmostEqual(row["fees"], estimate_fee("crypto", 100, 90, 0.2))
        self.assertAlmostEqual(row["pnl"], (90 - 100) * 0.2 - row["fees"])


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = configure_ledger(os.path.join(self.tmp.name, "pnl.json"))
        self.client = dashboard.app.test_client()
        self.password = dashboard.PASSWORD
        dashboard.PASSWORD = "secret"
        self.broker = dashboard.broker
        self.saved = {
            "clock": self.broker.clock, "account": self.broker.account,
            "positions": self.broker.positions, "filled_orders": self.broker.filled_orders,
            "portfolio_history": self.broker.portfolio_history,
        }
        now = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
        self.broker.clock = lambda: {
            "is_open": False, "now": now.isoformat(), "next_open": now.isoformat(),
            "next_close": now.isoformat(),
        }
        self.broker.account = lambda: {"equity": 1000, "cash": 1000, "buying_power": 1000,
                                        "day_pnl": 0, "day_pnl_pct": 0}
        self.broker.positions = lambda: []
        self.broker.filled_orders = lambda days=30: []
        self.broker.portfolio_history = lambda *a, **k: []
        self.ledger.record_open(
            symbol="SPY", asset_class="stock", side="long", qty=1, entry=10,
            stop=9, setup="gap_go")
        with patch("agent.log"):
            self.ledger.record_close(symbol="SPY", asset_class="stock", exit_price=12, reason="target")

    def tearDown(self):
        dashboard.PASSWORD = self.password
        for name, fn in self.saved.items():
            setattr(self.broker, name, fn)
        self.tmp.cleanup()

    def test_state_exposes_setup_pnl_behind_the_dashboard_password(self):
        blocked = self.client.get("/api/state")
        self.assertEqual(blocked.status_code, 401)
        response = self.client.get("/api/state", auth=("anyone", "secret"))
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertIn("setup_pnl", body)
        row = body["setup_pnl"]["by_setup"][0]
        self.assertEqual(row["setup"], "gap_go")
        self.assertEqual(row["asset_class"], "stock")
        self.assertEqual(row["trades"], 1)
        self.assertAlmostEqual(row["net_pnl"], 2)
        page = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page) as handle:
            html = handle.read()
        self.assertIn("PER-SETUP", html)
        self.assertIn("setupPnl", html)
        self.assertIn("renderSetupPnl", html)


if __name__ == "__main__":
    unittest.main()
