"""Booker, Dec 18: crypto removed from the dashboard; CRYPTO_ENABLED=false stops the crypto engine."""
import os
import re
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as dashboard
import config

PAGE = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
ROOT = os.path.join(os.path.dirname(__file__), "..")


def page():
    with open(PAGE) as handle:
        return handle.read()


class StocksOnlyPageTests(unittest.TestCase):
    def test_no_crypto_sections_in_the_markup(self):
        html = page()
        body = html.split("<body>", 1)[1].split("<script>", 1)[0]
        self.assertNotIn("crypto", body.lower())
        for marker in ('id="bookCrypto"', 'id="chartCrypto"', 'id="cryptoPositions"', 'id="cryptoFeed"',
                       'id="cryptoStats"', 'id="killCrypto"', 'id="resume"', 'id="cryptoPnl"'):
            self.assertNotIn(marker, html)

    def test_stocks_dashboard_pieces_are_kept(self):
        html = page()
        for marker in ("STOCKS PAPER BALANCE", "Profit vault", 'id="chartStocks"', "STOCKS EQUITY",
                       "Translucent candle tooltip", "20*60e3", "AGENT FEED", "PER-SETUP"):
            self.assertIn(marker, html)

    def test_page_script_parses(self):
        html = page()
        script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
        try:
            subprocess.run(["node", "--check", "-"], input=script, text=True, check=True,
                           capture_output=True)
        except FileNotFoundError:
            self.skipTest("node is not installed")


class CryptoDisabledTests(unittest.TestCase):
    def test_env_flag_turns_crypto_off(self):
        env = dict(os.environ, CRYPTO_ENABLED="false")
        code = "import config; print(config.CRYPTO_ENABLED)"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                             capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "False")

    def test_disabled_crypto_thread_is_not_started_and_state_says_off(self):
        started = []
        saved = {n: getattr(dashboard.broker, n) for n in
                 ("clock", "account", "positions", "filled_orders", "portfolio_history")}
        password = dashboard.PASSWORD
        now = datetime(2026, 12, 18, 20, 0, tzinfo=timezone.utc)
        dashboard.broker.clock = lambda: {"is_open": True, "now": now.isoformat(),
                                          "next_open": (now + timedelta(days=3)).isoformat(),
                                          "next_close": (now + timedelta(hours=1)).isoformat()}
        dashboard.broker.account = lambda: {"equity": 100000.0, "cash": 100000.0, "buying_power": 200000.0,
                                            "day_pnl": 0.0, "day_pnl_pct": 0.0}
        dashboard.broker.positions = lambda: []
        dashboard.broker.filled_orders = lambda days=30: []
        dashboard.broker.portfolio_history = lambda *a, **k: []
        dashboard.PASSWORD = ""
        try:
            with patch.object(dashboard, "run_agent", lambda: started.append("equities")), \
                    patch.object(dashboard, "run_crypto", lambda: started.append("crypto")), \
                    patch.object(dashboard, "run_learning", lambda: started.append("learning")), \
                    patch("config.CRYPTO_ENABLED", False):
                threads = dashboard.start_background()
                for thread in threads:
                    thread.join(2)
                self.assertNotIn("crypto", [t.name for t in threads])
                self.assertNotIn("crypto", started)
                self.assertIn("equities", started)
                body = dashboard.app.test_client().get("/api/state").get_json()
            self.assertFalse(body["crypto"]["enabled"])
            self.assertEqual(body["crypto"]["status"], "disabled")
        finally:
            for n, fn in saved.items():
                setattr(dashboard.broker, n, fn)
            dashboard.PASSWORD = password

    def test_stats_leave_out_crypto_fills(self):
        saved = {n: getattr(dashboard.broker, n) for n in
                 ("clock", "account", "positions", "filled_orders", "portfolio_history")}
        password = dashboard.PASSWORD
        now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
        dashboard.broker.clock = lambda: {"is_open": True, "now": now.isoformat(),
                                          "next_open": now.isoformat(), "next_close": now.isoformat()}
        dashboard.broker.account = lambda: {"equity": 100000.0, "cash": 100000.0, "buying_power": 200000.0,
                                            "day_pnl": 0.0, "day_pnl_pct": 0.0}
        dashboard.broker.positions = lambda: []
        dashboard.broker.portfolio_history = lambda *a, **k: []
        dashboard.broker.filled_orders = lambda days=30: [
            {"symbol": "AAPL", "side": "buy", "qty": 1, "price": 100.0, "time": now},
            {"symbol": "AAPL", "side": "sell", "qty": 1, "price": 101.0, "time": now + timedelta(minutes=5)},
            {"symbol": "BTC/USD", "side": "buy", "qty": 0.1, "price": 50000.0, "time": now},
            {"symbol": "BTC/USD", "side": "sell", "qty": 0.1, "price": 49000.0, "time": now + timedelta(minutes=5)},
        ]
        dashboard.PASSWORD = ""
        try:
            body = dashboard.app.test_client().get("/api/state").get_json()
        finally:
            for n, fn in saved.items():
                setattr(dashboard.broker, n, fn)
            dashboard.PASSWORD = password
        symbols = [t["symbol"] for t in body["stats"]["trades"]]
        self.assertIn("AAPL", symbols)
        self.assertNotIn("BTC/USD", symbols)


if __name__ == "__main__":
    unittest.main()
