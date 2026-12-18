"""Trade Log panel: scrollable closed stock trades with the dollar P&L on the far right."""
import os
import re
import shutil
import subprocess
import unittest

PAGE = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")


def page():
    with open(PAGE) as handle:
        return handle.read()


def script(html):
    return re.search(r"<script>(.*)<\/script>", html, re.S).group(1)


class TradeLogPageTests(unittest.TestCase):
    def setUp(self):
        self.html = page()

    def test_trade_log_sits_below_stocks_balance_and_above_equity_chart(self):
        # Booker, Dec 18: "Move trade log above equity chart" (stocks balance stays at the top).
        balance = self.html.index('id="bookStocks"')
        log = self.html.index('id="tradeLogPanel"')
        chart = self.html.index('id="chartStocks"')
        self.assertLess(balance, log)
        self.assertLess(log, chart)
        self.assertEqual(self.html.count('id="tradeLogPanel"'), 1)

    def test_old_closed_trades_table_is_removed(self):
        self.assertNotIn("CLOSED TRADES", self.html)
        self.assertNotIn('id="trades"', self.html)
        self.assertNotIn('$("trades")', self.html)

    def test_header_filters_and_scroll_window(self):
        for marker in ('<span class="tl-title">TRADE LOG</span>', 'id="tradeLogSum"',
                       'data-f="all"', 'data-f="wins"', 'data-f="losses"',
                       'green in a row', ".tl-scroll { height: 320px;"):
            self.assertIn(marker, self.html)

    def test_rows_lead_with_time_and_put_pnl_on_the_far_right(self):
        row = re.search(r"return '<div class=\"tl-row '.*?tl-pnl.*?</div>';", self.html, re.S).group(0)
        self.assertLess(row.index("tl-time"), row.index("tl-desc"))
        self.assertLess(row.index("tl-desc"), row.index("tl-pnl"))
        self.assertNotIn("LONG", row)
        self.assertNotIn("SHORT", row)
        self.assertIn("font: 700 18px", self.html)
        self.assertIn(".tl-pnl { font-size: 16px; }", self.html)
        self.assertIn("border-right: 4px solid transparent", self.html)

    def test_page_script_parses(self):
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        subprocess.run(["node", "--check", "-"], input=script(self.html), text=True, check=True,
                       capture_output=True)


HARNESS = r"""
const fs = require("fs");
const html = fs.readFileSync(process.argv[2], "utf8");
const src = html.match(/<script>([\s\S]*)<\/script>/)[1];
const start = src.indexOf("// ---- Trade log:");
const end = src.indexOf("document.querySelectorAll(\"#tradeLogFilters button\")", start);
const fns = src.slice(start, end);
const isCryptoSym = sym => String(sym || "").includes("/");
const esc = s => String(s).replace(/[&<>]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;"}[c]));
const usd = (n, sign) => (n < 0 ? "-" : sign && n > 0 ? "+" : "") + "$" + Math.abs(n).toFixed(2);
eval(fns + "\nglobalThis.tlBuild = tlBuild;");
const state = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const rows = tlBuild(state);
console.log(JSON.stringify(rows.map(r => ({label: r.label, symbol: r.symbol, pnl: Math.round(r.pnl * 100) / 100, setup: r.setup, exit: r.exit}))));
"""


def marker(kind, symbol, side, qty, pnl, ts, setup="or_break", reason=""):
    return {"kind": kind, "symbol": symbol, "side": side, "qty": qty, "pnl": pnl, "ts": ts,
            "setup": setup, "reason": reason}


class TradeLogDataTests(unittest.TestCase):
    def run_build(self, state):
        import json
        import tempfile
        if not shutil.which("node"):
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory() as tmp:
            harness = os.path.join(tmp, "harness.js")
            data = os.path.join(tmp, "state.json")
            with open(harness, "w") as fh:
                fh.write(HARNESS)
            with open(data, "w") as fh:
                json.dump(state, fh)
            out = subprocess.run(["node", harness, PAGE, data], capture_output=True, text=True, check=True)
        return json.loads(out.stdout)

    def test_partial_exit_fills_group_into_one_trade_and_eod_closes_are_kept(self):
        markers = [
            marker("entry", "IWM", "buy", 46, None, "2026-12-18T15:01:00Z"),
            marker("exit", "IWM", "sell", 38, 54.72, "2026-12-18T17:48:10Z", reason="target"),
            marker("exit", "IWM", "sell", 8, 11.44, "2026-12-18T17:48:20Z", reason="target"),
            marker("entry", "AMD", "sell_short", 25, None, "2026-12-18T15:30:00Z"),
            marker("exit", "AMD", "buy", 25, -63.5, "2026-12-18T15:38:00Z"),
            marker("entry", "AAPL", "buy", 9, None, "2026-12-18T15:02:00Z", setup="momentum"),
            marker("exit", "AAPL", "sell", 4, 25.0, "2026-12-18T20:51:33Z", setup="momentum", reason="eod"),
            marker("exit", "AAPL", "sell", 5, 30.97, "2026-12-18T20:51:35Z", setup="momentum", reason="eod"),
            marker("entry", "BTC/USD", "buy", 0.1, None, "2026-12-18T15:00:00Z"),
            marker("exit", "BTC/USD", "sell", 0.1, 12.0, "2026-12-18T16:00:00Z"),
        ]
        rows = self.run_build({"books": {"stocks": {"chart": {"markers": markers}}}})
        self.assertEqual([r["symbol"] for r in rows], ["AAPL", "IWM", "AMD"])  # newest first, no crypto
        self.assertEqual(rows[0]["pnl"], 55.97)
        self.assertEqual(rows[0]["label"], "12/18 3:51p")
        self.assertEqual((rows[0]["setup"], rows[0]["exit"]), ("momentum", "eod"))
        self.assertEqual(rows[1]["pnl"], 66.16)
        self.assertEqual(rows[1]["exit"], "target")
        self.assertEqual(rows[2]["pnl"], -63.5)
        self.assertAlmostEqual(sum(r["pnl"] for r in rows), 58.63, places=2)

    def test_falls_back_to_stats_trades_when_no_markers(self):
        state = {"books": {"stocks": {}}, "stats": {"trades": [
            {"symbol": "SPY", "side": "long", "pnl": 10.5, "closed": "Dec 18 12:40", "minutes": 30},
            {"symbol": "ETH/USD", "side": "long", "pnl": 3.0, "closed": "Dec 18 11:00", "minutes": 5},
        ]}}
        rows = self.run_build(state)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "12/18 12:40p")
