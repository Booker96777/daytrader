"""Pipeline strip and signal line helpers (display only)."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app as dashboard
import pipeline

NOW = datetime(2026, 12, 14, 12, 0, 0)


def row(kind, minutes_ago=1, **data):
    return {"ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds"), "type": kind, **data}


def stage(out, stage_id):
    return next(s for s in out["stages"] if s["id"] == stage_id)


class StageMappingTests(unittest.TestCase):
    def test_every_stage_has_a_real_event_type(self):
        logged = set()
        here = os.path.dirname(__file__)
        for name in ("agent.py", "crypto_agent.py", "setup_pnl.py"):
            with open(os.path.join(here, "..", name)) as handle:
                logged.update(
                    part.split('"')[0]
                    for part in handle.read().split('log("')[1:])
        # crypto_agent picks the exit kind in a variable before it logs.
        logged.update(("crypto_stop", "crypto_target"))
        for item in pipeline.STAGES:
            for kind in item["types"]:
                self.assertIn(kind, logged, f"{item['id']} lists {kind}, which no code logs")

    def test_stage_ids_are_unique_and_books_known(self):
        ids = [s["id"] for s in pipeline.STAGES]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({s["book"] for s in pipeline.STAGES} <= {"stocks", "crypto"})

    def test_empty_log_is_all_idle(self):
        out = pipeline.build([], now=NOW)
        self.assertEqual(len(out["stages"]), len(pipeline.STAGES))
        self.assertTrue(all(s["last_ts"] is None and s["age_s"] is None and s["count_1h"] == 0 for s in out["stages"]))
        self.assertIsNone(out["signal"])

    def test_events_light_only_their_own_stage(self):
        rows = [
            row("crypto_account", 3, equity=49000),
            row("crypto_blocked", 2, symbol="ETH/USD", qty=1, side="buy", why="Max positions reached."),
            row("crypto_trade", 1, symbol="SOL/USD", qty=2.5, side="buy", price=57.8, setup="ema_pullback"),
        ]
        out = pipeline.build(rows, now=NOW)
        self.assertEqual(stage(out, "crypto_data")["age_s"], 180)
        self.assertEqual(stage(out, "crypto_risk")["last_type"], "crypto_blocked")
        self.assertEqual(stage(out, "crypto_exec")["count_1h"], 1)
        self.assertIsNone(stage(out, "crypto_exit")["last_ts"])
        self.assertIsNone(stage(out, "stocks_exec")["last_ts"])

    def test_stock_trade_intent_splits_executor_and_exit(self):
        rows = [row("trade", 5, symbol="TSLA", qty=10, side="buy", price=360, intent="open"),
                row("trade", 2, symbol="TSLA", qty=10, side="sell", price=361, intent="close")]
        out = pipeline.build(rows, now=NOW)
        self.assertEqual(stage(out, "stocks_exec")["age_s"], 300)
        self.assertEqual(stage(out, "stocks_exit")["age_s"], 120)

    def test_setup_pnl_splits_by_asset_class_and_summary_is_ignored(self):
        rows = [row("setup_pnl", 4, asset_class="crypto", symbol="BTC/USD", setup="orb", pnl=-9.5, reason="stop"),
                row("setup_pnl_summary", 1, trades=3)]
        out = pipeline.build(rows, now=NOW)
        self.assertEqual(stage(out, "crypto_pnl")["age_s"], 240)
        self.assertIsNone(stage(out, "stocks_pnl")["last_ts"])
        self.assertIsNone(out["signal"])

    def test_old_events_age_out_of_the_hourly_count(self):
        rows = [row("blocked", 200, symbol="AAPL", qty=1, side="buy", why="x"), row("blocked", 10, symbol="AAPL", qty=1, side="buy", why="y")]
        out = pipeline.build(rows, now=NOW)
        self.assertEqual(stage(out, "stocks_risk")["count_1h"], 1)
        self.assertEqual(stage(out, "stocks_risk")["detail"], "blocked: y (AAPL)")

    def test_bad_timestamps_do_not_crash(self):
        out = pipeline.build([{"ts": "nonsense", "type": "crypto_trade", "symbol": "X/USD"}], now=NOW)
        self.assertIsNone(stage(out, "crypto_exec")["age_s"])
        self.assertEqual(out["signal"]["type"], "crypto_trade")


class SignalLineTests(unittest.TestCase):
    def test_crypto_trade_line(self):
        line = pipeline.describe(row("crypto_trade", symbol="SOL/USD", qty=13.956, side="buy", price=57.79, setup="ema_pullback"))
        self.assertEqual(line, "SOL/USD · long · ema_pullback · BUY 13.956 @ $57.7900")

    def test_score_only_when_the_event_has_one(self):
        base = dict(symbol="BTC/USD", qty=1, side="buy", price=100000, setup="orb")
        self.assertNotIn("score", pipeline.describe(row("crypto_trade", **base)))
        self.assertIn("score 0.82", pipeline.describe(row("crypto_trade", score=0.82, **base)))

    def test_blocked_declined_halted_lines(self):
        self.assertEqual(pipeline.describe(row("crypto_declined", why="max positions")), "no entry: max positions")
        self.assertEqual(pipeline.describe(row("halted", why="Daily loss limit hit")), "halted: Daily loss limit hit")
        self.assertEqual(pipeline.describe(row("crypto_blocked", symbol="DOGE/USD", why="spread too wide")), "blocked: spread too wide (DOGE/USD)")

    def test_exit_lines(self):
        stop = pipeline.describe(row("crypto_stop", symbol="LINK/USD", price=9.5, pnl=-123.2))
        self.assertEqual(stop, "LINK/USD · stopped out · @ $9.5000 · -$123.20")
        self.assertIn("target hit", pipeline.describe(row("crypto_target", symbol="ETH/USD", price=1500, pnl=50)))
        close = pipeline.describe(row("trade", symbol="TSLA", qty=34, side="sell", price=362.69, intent="close"))
        self.assertEqual(close, "TSLA · EXIT SELL 34 @ $362.6900")

    def test_latest_decision_wins_and_carries_tone(self):
        rows = [row("crypto_trade", 9, symbol="SOL/USD", qty=1, side="buy", price=50, setup="s"),
                row("crypto_account", 5), row("setup_pnl_summary", 4),
                row("crypto_blocked", 3, symbol="ETH/USD", why="Max positions reached.")]
        sig = pipeline.build(rows, now=NOW)["signal"]
        self.assertEqual(sig["type"], "crypto_blocked")
        self.assertEqual(sig["tone"], "bad")
        self.assertEqual(sig["book"], "crypto")
        self.assertEqual(sig["age_s"], 180)
        self.assertIsNone(sig["score"])

    def test_long_text_is_clipped(self):
        text = pipeline.describe(row("declined", why="x " * 200))
        self.assertLessEqual(len(text), pipeline.DETAIL_MAX)


class TailRowsTests(unittest.TestCase):
    def test_reads_only_the_tail_and_skips_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "log.jsonl")
            with open(path, "w") as handle:
                for i in range(2000):
                    handle.write(json.dumps({"ts": "2026-12-14T00:00:00", "type": "setup_pnl_summary", "i": i}) + "\n")
                handle.write("not json\n")
                handle.write(json.dumps({"ts": "2026-12-14T01:00:00", "type": "crypto_trade", "symbol": "SOL/USD"}) + "\n")
            rows = pipeline.tail_rows(path, max_bytes=20_000)
            self.assertLess(len(rows), 2000)
            self.assertEqual(rows[-1]["type"], "crypto_trade")
            self.assertTrue(all(isinstance(r, dict) for r in rows))

    def test_missing_file_is_empty(self):
        self.assertEqual(pipeline.tail_rows("/nonexistent/log.jsonl"), [])


class StateEndpointTests(unittest.TestCase):
    def test_state_carries_pipeline_and_keeps_events(self):
        saved = dashboard.PASSWORD
        dashboard.PASSWORD = ""
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "log.jsonl")
                now = datetime.now()
                with open(path, "w") as handle:
                    handle.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "type": "crypto_trade",
                                             "symbol": "SOL/USD", "qty": 1, "side": "buy", "price": 50, "setup": "s"}) + "\n")
                    handle.write(json.dumps({"ts": now.isoformat(timespec="seconds"), "type": "setup_pnl_summary", "trades": 1}) + "\n")
                with patch.object(dashboard.config, "LOG_FILE", path):
                    body = dashboard.app.test_client().get("/api/state").get_json()
            self.assertIn("pipeline", body)
            self.assertEqual(body["pipeline"]["signal"]["type"], "crypto_trade")
            self.assertEqual([e["type"] for e in body["events"]], ["crypto_trade", "setup_pnl_summary"])
        finally:
            dashboard.PASSWORD = saved

    def test_pipeline_failure_never_breaks_state(self):
        saved = dashboard.PASSWORD
        dashboard.PASSWORD = ""
        try:
            with patch.object(dashboard.pipeline, "build", side_effect=RuntimeError("boom")):
                body = dashboard.app.test_client().get("/api/state").get_json()
            self.assertEqual(body["pipeline"]["stages"], [])
            self.assertIn("boom", body["pipeline"]["error"])
        finally:
            dashboard.PASSWORD = saved


class DashboardPageTests(unittest.TestCase):
    """The page only gains markup and styling; no new scripts or services."""

    @classmethod
    def setUpClass(cls):
        page = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page) as handle:
            cls.html = handle.read()

    def test_new_panels_are_present(self):
        for marker in ('id="pipe"', 'id="sigline"', 'id="tapeTrack"',
                       'id="tradeLogPanel"'):  # Trade Log replaced the old closed-trades WIN/LOSS badges
            self.assertIn(marker, self.html)

    def test_book_balances_lead_and_combined_hero_is_gone(self):
        # Booker, Dec 17: stocks and crypto balances back at the top, no combined P&L headline.
        for marker in ('id="pnlHero"', 'id="odo"', 'COMBINED P&amp;L', 'renderHero'):
            self.assertNotIn(marker, self.html)
        main = self.html.index("<main>")
        books = self.html.index('id="booksWrap"')
        pipe = self.html.index('id="pipePanel"')
        self.assertLess(main, books)
        self.assertLess(books, pipe)
        first_section = self.html.index("<section", main)
        self.assertEqual(first_section, self.html.index('<section class="wide" id="booksWrap">'))

    def test_theme_is_unchanged(self):
        for token in ("--bg: #0b0f14", "JetBrains Mono", "--green: #3ddc97", "--red: #ff5c6c",
                      "--amber: #ffb84d", "--blue: #5aa9ff"):
            self.assertIn(token, self.html)

    def test_respects_reduced_motion(self):
        self.assertIn("prefers-reduced-motion: reduce", self.html)
        self.assertIn("REDUCED", self.html)

    def test_no_new_external_scripts(self):
        self.assertNotIn("<script src", self.html)
        self.assertEqual(self.html.count("https://"), 2)  # the existing Google Fonts links only

    def test_no_heavy_shadows(self):
        import re
        for blur in re.findall(r"box-shadow:[^;]*?(\d+)px", self.html):
            self.assertLessEqual(int(blur), 14)

    def test_trade_table_has_badges_and_unchanged_equity_chart_hooks(self):
        self.assertIn("WIN", self.html)
        self.assertIn("LOSS", self.html)
        for hook in ("drawEquity", "eqModel", "eqmark", "eqpulse", "eqHover"):
            self.assertIn(hook, self.html)


if __name__ == "__main__":
    unittest.main()
