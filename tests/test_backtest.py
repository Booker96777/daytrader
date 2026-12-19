"""Backtest fills, costs, and the live setup/stop/cooldown rules. No network."""
import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import config
import crypto_market
import market
from backtest import (
    Backtester, crypto_round_trip_pct, fee_dollars, fetch_history, fill_price,
    main, render_table, resolve_costs, resolve_exit, run_backtest,
)
from broker import Broker
from crypto_risk import crypto_qty_for
from risk import shares_for

ET = ZoneInfo("America/New_York")

STOCK = {
    "allow_near": False, "near_pct": 0.1, "near_size": 0.5, "momentum_bars": 30,
    "min_rvol": 0, "min_rvol_near": 0, "opening_range_minutes": 5,
    "extension_full": 50, "extension_near": 50, "gap_min_pct": 50, "gap_window_minutes": 1,
    "or_short_confirm_bars": 1,
}
ZERO = {
    "stock_commission_per_share": 0, "stock_slippage_pct": 0,
    "crypto_fee_pct": 0, "crypto_spread_pct": 0,
}


def at(hour, minute, day=10):
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


def bar(when, o, h, l, c, v=10_000):
    return {"t": when, "o": o, "h": h, "l": l, "c": c, "v": v}


def stock_breakout():
    """5-minute opening range, then a long break that can be held or closed."""
    bars = []
    for minute in range(30, 35):
        bars.append(bar(at(9, minute), 100, 100.2, 99.8, 100))
    bars.append(bar(at(9, 35), 100.4, 101.2, 100.3, 101))
    return bars


def stock_target_bars():
    bars = stock_breakout()
    bars.append(bar(at(9, 36), 101, 101.3, 100.6, 101.1))
    bars.append(bar(at(9, 37), 101.1, 110, 100.8, 108))
    return bars


def stock_stop_gap_bars():
    bars = stock_breakout()
    bars.append(bar(at(9, 36), 101, 101.3, 100.6, 101.1))
    bars.append(bar(at(9, 37), 90, 92, 89, 91))
    return bars


def quiet_until_break(symbol_hour=10):
    bars = [bar(at(9, minute), 100, 100, 99.8, 100) for minute in range(30, 35)]
    bars.append(bar(at(symbol_hour, 0), 101, 103, 100.8, 102.5))
    bars.append(bar(at(symbol_hour, 1), 102.5, 102.8, 102.2, 102.6))
    return bars


def crypto_trend(last=100.0, n=48):
    start = at(0, 15)
    first = last * 0.92
    bars = []
    for i in range(n):
        if i < n - 1:
            close = first + (last * 0.985 - first) * (i / (n - 2))
        else:
            close = last
        bars.append(bar(
            start + timedelta(minutes=15 * i), close * 0.998, close * 1.001,
            min(close * 0.998, close) * 0.998, close, v=1000))
    return bars


class CostTests(unittest.TestCase):
    def test_stock_commission_defaults_to_zero_and_slippage_is_adverse(self):
        costs = resolve_costs()
        self.assertEqual(costs["stock_commission_per_share"], 0)
        self.assertEqual(costs["stock_slippage_pct"], 0)
        slipped = resolve_costs({"stock_slippage_pct": 0.02, "stock_commission_per_share": 0})
        self.assertAlmostEqual(fill_price(100, "long", "stock", slipped, opening=True), 100.02)
        self.assertAlmostEqual(fill_price(100, "long", "stock", slipped, opening=False), 99.98)
        self.assertAlmostEqual(fill_price(100, "short", "stock", slipped, opening=True), 99.98)
        self.assertAlmostEqual(fill_price(100, "short", "stock", slipped, opening=False), 100.02)
        self.assertEqual(fee_dollars(100, 10, "stock", costs), 0)
        charged = resolve_costs({"stock_commission_per_share": 0.05})
        self.assertAlmostEqual(fee_dollars(100, 10, "stock", charged), 0.5)

    def test_crypto_default_round_trip_is_the_live_taker_fee_plus_spread(self):
        costs = resolve_costs()
        trip = crypto_round_trip_pct(costs)
        self.assertAlmostEqual(trip, 2 * config.CRYPTO_TAKER_FEE_PCT + config.CRYPTO_SPREAD_BUFFER_PCT)
        self.assertGreaterEqual(trip, 0.5)
        self.assertLessEqual(trip, 0.65)
        # Half the spread on each side, plus the taker fee on the notional.
        entry = fill_price(100, "long", "crypto", costs, opening=True)
        exit_px = fill_price(100, "long", "crypto", costs, opening=False)
        self.assertGreater(entry, 100)
        self.assertLess(exit_px, 100)
        self.assertAlmostEqual((entry / 100 - 1) * 100, costs["crypto_spread_pct"] / 2)
        fee = fee_dollars(entry, 2, "crypto", costs) + fee_dollars(exit_px, 2, "crypto", costs)
        self.assertAlmostEqual(fee, (entry + exit_px) * 2 * costs["crypto_fee_pct"] / 100)

    def test_stop_fills_before_target_on_the_same_bar(self):
        both = {"o": 100, "h": 120, "l": 90, "c": 110}
        self.assertEqual(resolve_exit("long", both, stop=95, target=110), ("stop", 95))
        self.assertEqual(resolve_exit("short", both, stop=105, target=90)[0], "stop")
        self.assertEqual(resolve_exit("long", {"o": 94, "h": 96, "l": 93, "c": 95}, 95, 110), ("stop", 94))
        self.assertEqual(resolve_exit("long", {"o": 111, "h": 112, "l": 108, "c": 109}, 95, 110), ("target", 111))
        self.assertEqual(resolve_exit("short", {"o": 106, "h": 107, "l": 100, "c": 101}, 105, 90), ("stop", 106))
        self.assertIsNone(resolve_exit("long", {"o": 100, "h": 101, "l": 99, "c": 100}, 95, 110)[0])


class ReplayTests(unittest.TestCase):
    def _run_stock(self, bars, symbols=None, costs=None, **kwargs):
        return run_backtest(
            bars=bars, mode="stocks", symbols=symbols, costs=costs or ZERO,
            stock_params=STOCK, equity=100_000, **kwargs)

    def test_injected_bars_do_not_call_the_fetcher(self):
        def boom(*_a, **_k):
            raise AssertionError("fetcher was called")
        report = Backtester(
            bars={"SPY": stock_target_bars()}, mode="stocks", costs=ZERO,
            stock_params=STOCK, fetcher=boom).run()
        self.assertTrue(report["trades"])
        self.assertEqual(report["trades"][0]["symbol"], "SPY")

    def test_replay_calls_the_live_stock_signal_and_sizer(self):
        seen = []
        real_signals = market.signals_for

        def wrapped(*args, **kwargs):
            seen.append(args[0])
            return real_signals(*args, **kwargs)

        with patch("backtest.market.signals_for", wrapped), \
                patch("backtest.shares_for", wraps=shares_for) as sized:
            report = self._run_stock({"SPY": stock_target_bars()})
        self.assertIn("SPY", seen)
        self.assertTrue(sized.called)
        self.assertEqual(report["trades"][0]["setup"], "or_break")
        self.assertEqual(report["trades"][0]["side"], "long")
        self.assertEqual(report["trades"][0]["exit_reason"], "target")
        self.assertGreater(report["trades"][0]["pnl"], 0)
        self.assertEqual(report["trades"][0]["fees"], 0)
        self.assertAlmostEqual(report["trades"][0]["r_multiple"], 1.5, delta=0.15)
        self.assertEqual(report["open_positions"], 0)
        self.assertAlmostEqual(
            report["ending_equity"], report["start_equity"] + report["overall"]["net_pnl"])

    def test_a_gap_through_the_stop_loses_and_same_bar_conflict_stops(self):
        stopped = self._run_stock({"SPY": stock_stop_gap_bars()})
        self.assertEqual(stopped["trades"][0]["exit_reason"], "stop")
        self.assertLess(stopped["trades"][0]["pnl"], 0)
        self.assertLess(stopped["trades"][0]["r_multiple"], -1)

        conflict = stock_breakout()
        conflict.append(bar(at(9, 36), 101, 130, 50, 90))
        report = self._run_stock({"SPY": conflict})
        self.assertEqual(len(report["trades"]), 1)
        self.assertEqual(report["trades"][0]["exit_reason"], "stop")

    def test_slippage_and_commission_reduce_the_stock_pnl(self):
        clean = self._run_stock({"SPY": stock_target_bars()})
        slipped = self._run_stock({"SPY": stock_target_bars()}, costs={
            "stock_slippage_pct": 1, "stock_commission_per_share": 0.05,
            "crypto_fee_pct": 0, "crypto_spread_pct": 0,
        })
        self.assertGreater(slipped["trades"][0]["entry"], clean["trades"][0]["entry"])
        self.assertLess(slipped["trades"][0]["exit"], clean["trades"][0]["exit"])
        self.assertLess(slipped["trades"][0]["pnl"], clean["trades"][0]["pnl"])
        qty = slipped["trades"][0]["qty"]
        self.assertAlmostEqual(slipped["trades"][0]["fees"], 0.05 * qty * 2)

    def test_short_breakdown_profits_when_price_falls(self):
        bars = []
        for minute in range(30, 35):
            bars.append(bar(at(9, minute), 100.2, 100.5, 100, 100.2))
        bars.append(bar(at(9, 35), 99.6, 99.8, 99.1, 99.2))
        bars.append(bar(at(9, 36), 99.2, 99.4, 99.0, 99.1))
        bars.append(bar(at(9, 37), 99.1, 99.3, 90, 91))
        report = self._run_stock({"NVDA": bars})
        trade = report["trades"][0]
        self.assertEqual(trade["setup"], "or_break")
        self.assertEqual(trade["side"], "short")
        self.assertEqual(trade["exit_reason"], "target")
        self.assertGreater(trade["pnl"], 0)

    def test_daily_loss_halt_blocks_the_next_symbol(self):
        qqq = quiet_until_break(10)
        qqq.append(bar(at(10, 2), 102.6, 120, 102.4, 115))
        bars = {"SPY": stock_stop_gap_bars(), "QQQ": qqq}
        with patch("config.DAILY_LOSS_LIMIT_PCT", 1):
            halted = self._run_stock(bars)
        self.assertEqual([t["symbol"] for t in halted["trades"]], ["SPY"])
        self.assertEqual(halted["open_positions"], 0)
        self.assertTrue(any(h["asset_class"] == "stock" for h in halted["halts"]))
        self.assertGreater(halted["overall"]["max_drawdown"], 0)
        open_book = self._run_stock(bars)
        self.assertEqual(sorted({t["symbol"] for t in open_book["trades"]}), ["QQQ", "SPY"])

    def test_trade_cap_position_cap_and_gross_cap(self):
        qqq = quiet_until_break(10)
        qqq.append(bar(at(10, 2), 102.6, 120, 102.4, 115))
        bars = {"SPY": stock_target_bars(), "QQQ": qqq}
        with patch("config.MAX_TRADES_PER_DAY", 1):
            capped = self._run_stock(bars)
        self.assertEqual([t["symbol"] for t in capped["trades"]], ["SPY"])
        self.assertEqual(capped["open_positions"], 0)
        held = {
            "SPY": stock_breakout() + [
                bar(at(9, 36), 101, 101.2, 100.7, 101),
                bar(at(10, 5), 101, 120, 100.8, 115),
            ],
            "QQQ": qqq,
        }
        with patch("config.MAX_OPEN_POSITIONS", 1), patch("config.MAX_TRADES_PER_DAY", 30):
            one_slot = self._run_stock(held)
        self.assertEqual([t["symbol"] for t in one_slot["trades"]], ["SPY"])
        both = self._run_stock(held)
        self.assertEqual(sorted(t["symbol"] for t in both["trades"]), ["QQQ", "SPY"])
        with patch("config.MAX_GROSS_EXPOSURE_PCT", 0.01):
            tiny = self._run_stock({"SPY": stock_target_bars()})
        self.assertEqual(tiny["trades"], [])

    def test_end_of_day_flattens_a_stock_that_never_hit_its_stop(self):
        bars = stock_breakout()
        bars.append(bar(at(9, 36), 101, 101.2, 100.7, 101.05))
        bars.append(bar(at(15, 50), 101.2, 101.4, 101.0, 101.3))
        report = self._run_stock({"SPY": bars})
        self.assertEqual(report["trades"][0]["exit_reason"], "eod")
        self.assertEqual(report["open_positions"], 0)
        self.assertAlmostEqual(report["trades"][0]["exit"], 101.3)

    def test_crypto_target_pays_the_live_fee_and_uses_live_signals(self):
        bars = crypto_trend()
        nxt = bars[-1]["t"] + timedelta(minutes=15)
        last = bars[-1]["c"]
        bars.append(bar(nxt, last, last * 1.08, last * 0.995, last * 1.05, v=1000))
        seen = []
        real = crypto_market.signals_for

        def wrapped(*args, **kwargs):
            seen.append(args[0])
            return real(*args, **kwargs)

        with patch("backtest.crypto_market.signals_for", wrapped), \
                patch("backtest.crypto_qty_for", wraps=crypto_qty_for) as sized:
            report = run_backtest(bars={"BTC/USD": bars}, mode="crypto", equity=100_000)
        self.assertIn("BTC/USD", seen)
        self.assertTrue(sized.called)
        trade = report["trades"][0]
        self.assertEqual(trade["asset_class"], "crypto")
        self.assertEqual(trade["side"], "long")
        self.assertIn(trade["setup"], {"momentum", "rolling_range", "vwap", "ema_cross", "ema_pullback"})
        self.assertEqual(trade["exit_reason"], "target")
        self.assertGreater(trade["fees"], 0)
        self.assertAlmostEqual(trade["pnl"], trade["gross_pnl"] - trade["fees"])
        self.assertGreater(trade["pnl"], 0)
        costs = report["costs"]
        self.assertAlmostEqual(crypto_round_trip_pct(costs), 0.6, places=2)
        expected_fee = (trade["entry"] + trade["exit"]) * trade["qty"] * costs["crypto_fee_pct"] / 100
        self.assertAlmostEqual(trade["fees"], expected_fee)

    def test_crypto_trail_and_cooldown(self):
        # Momentum and the rolling range stay quiet so the one pullback can be trailed
        # without an earlier target. Stops and the ratchet are still the live ones.
        params = dict(config.crypto_signal_params(), momentum_bars=500, rolling_range_bars=500, min_rvol=0)
        start = at(0, 15)
        bars = []
        price = 100.0
        for i in range(40):
            price *= 1.0015
            bars.append(bar(start + timedelta(minutes=15 * i), price * 0.999, price * 1.001,
                            price * 0.998, price, v=1000))
        last = bars[-1]["c"]
        stamp = bars[-1]["t"]
        bars.append(bar(stamp + timedelta(minutes=15), last, last * 1.003, last * 0.992, last * 1.001, v=1000))
        bars.append(bar(stamp + timedelta(minutes=30), last * 1.005, last * 1.032, last * 1.004, last * 1.028, v=1000))
        bars.append(bar(stamp + timedelta(minutes=45), last * 1.02, last * 1.022, last * 0.995, last, v=1000))
        trailed = run_backtest(
            bars={"BTC/USD": bars}, mode="crypto", costs=ZERO, equity=100_000, crypto_params=params)
        trade = trailed["trades"][0]
        self.assertEqual(trade["exit_reason"], "trail")
        self.assertGreater(trade["pnl"], 0)
        self.assertLess(trade["r_multiple"], 1.5)

        fast = crypto_trend()
        stamp = fast[-1]["t"]
        price = fast[-1]["c"]
        for step in range(1, 10):
            price *= 1.02
            fast.append(bar(
                stamp + timedelta(minutes=15 * step), price * 0.995, price * 1.01,
                price * 0.99, price, v=8000))

        def wait_after_exit(report):
            gaps = []
            rows = report["trades"]
            for earlier, later in zip(rows, rows[1:]):
                left = datetime.fromisoformat(earlier["exit_time"])
                right = datetime.fromisoformat(later["entry_time"])
                gaps.append((right - left).total_seconds())
            return gaps

        cooled = run_backtest(bars={"ETH/USD": fast}, mode="crypto", costs=ZERO, equity=100_000)
        gaps = wait_after_exit(cooled)
        self.assertGreaterEqual(len(cooled["trades"]), 2)
        self.assertTrue(gaps)
        self.assertTrue(all(gap >= 30 * 60 - 1 for gap in gaps))
        with patch("config.CRYPTO_COOLDOWN_MINUTES", 0):
            rushed = run_backtest(bars={"ETH/USD": fast}, mode="crypto", costs=ZERO, equity=100_000)
        rushed_gaps = wait_after_exit(rushed)
        self.assertTrue(any(gap < 30 * 60 for gap in rushed_gaps))

    def test_table_breaks_down_by_setup_and_class(self):
        report = self._run_stock({"SPY": stock_target_bars()})
        text = render_table(report)
        self.assertIn("overall", text)
        self.assertIn("or_break", text)
        self.assertIn("stock", text)
        row = next(r for r in report["by_setup"] if r["setup"] == "or_break")
        self.assertEqual(row["asset_class"], "stock")
        self.assertEqual(row["trades"], 1)
        self.assertAlmostEqual(row["win_rate"], 100)
        self.assertAlmostEqual(row["expectancy"], row["net_pnl"])
        self.assertIsNone(row["profit_factor"])
        keys = {"trades", "win_rate", "avg_win", "avg_loss", "avg_r", "profit_factor",
                "expectancy", "net_pnl", "max_drawdown"}
        self.assertTrue(keys <= set(report["overall"]))


class LoaderTests(unittest.TestCase):
    def test_fetch_history_uses_the_broker_and_not_a_hardcoded_rule(self):
        class Book:
            def __init__(self):
                self.stock = None
                self.crypto = None

            def historical_stock_bars(self, symbols, days, minutes=1):
                self.stock = (list(symbols), days, minutes)
                return {"SPY": []}

            def historical_crypto_bars(self, symbols, days, minutes=None):
                self.crypto = (list(symbols), days, minutes)
                return {"BTC/USD": []}

        book = Book()
        fetch_history("both", ["spy", "BTCUSD"], 12, broker=book)
        self.assertEqual(book.stock[0], ["SPY"])
        self.assertEqual(book.stock[1:], (12, 1))
        self.assertEqual(book.crypto[0], ["BTC/USD"])
        self.assertEqual(book.crypto[1], 12)
        self.assertEqual(book.crypto[2], config.CRYPTO_BAR_MINUTES)

    def test_historical_adapters_keep_timestamps_and_crypto_volume(self):
        when = datetime(2026, 12, 10, 15, 0, tzinfo=ET)
        broker = Broker.__new__(Broker)

        class StockBar:
            timestamp = when
            open, high, low, close, volume = 1, 2, 0.5, 1.5, 10

        broker._fetch_bars = lambda symbols, minutes, days=6: {"SPY": [StockBar()]}
        stock = broker.historical_stock_bars(["SPY"], days=10, minutes=1)
        self.assertEqual(stock["SPY"][0]["t"], when)
        self.assertEqual(stock["SPY"][0]["v"], 10)
        self.assertEqual(stock["SPY"][0]["c"], 1.5)

        broker._fetch_crypto_bars = lambda symbols, minutes=None, hours=None: {
            "BTC/USD": [{"t": when, "o": 10, "h": 11, "l": 9, "c": 10.5, "v": 0.4}]}
        crypto = broker.historical_crypto_bars(["BTC/USD"], days=3, minutes=15)
        self.assertEqual(crypto["BTC/USD"][0]["v"], 0.4)
        self.assertEqual(crypto["BTC/USD"][0]["t"], when)

    def test_cli_writes_json_and_csv_from_injected_bars(self):
        with tempfile.TemporaryDirectory() as tmp:
            bars_path = os.path.join(tmp, "bars.json")
            json_path = os.path.join(tmp, "out.json")
            csv_path = os.path.join(tmp, "out.csv")
            payload = {"SPY": []}
            rows = stock_target_bars() + [bar(at(9, 38), 108, 108.5, 105, 106)]
            for row in rows:
                item = dict(row)
                item["t"] = row["t"].isoformat()
                payload["SPY"].append(item)
            with open(bars_path, "w") as handle:
                json.dump(payload, handle)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "--mode", "stocks", "--bars", bars_path, "--symbols", "SPY",
                    "--stock-slippage-pct", "0", "--stock-commission", "0",
                    "--json", json_path, "--csv", csv_path, "--equity", "50000",
                ])
            self.assertEqual(code, 0)
            self.assertIn("or_break", stdout.getvalue())
            self.assertIn("overall", stdout.getvalue())
            with open(json_path) as handle:
                body = json.load(handle)
            self.assertIn("or_break", {row["setup"] for row in body["by_setup"]})
            self.assertIn("win_rate", body["overall"])
            with open(csv_path) as handle:
                rows = list(csv.DictReader(handle))
            self.assertTrue(any(row["symbol"] == "SPY" and row["setup"] == "or_break" for row in rows))
            self.assertEqual(main(["--bars", os.path.join(tmp, "missing.json")]), 2)


# ---- backtest safeguards ---------------------------------------------------
import random
import time as _time

from backtest import exit_is_ambiguous, split_frozen_oos, without_best_trade

SLIP_1 = dict(ZERO, stock_slippage_pct=1)
TRAIL = dict(STOCK, or_break_trail=True, or_break_trail_arm_r=1.5, or_break_trail_offset_r=1.0)


def short_breakdown():
    """Opening range, a short break, and the entry fill bar."""
    bars = [bar(at(9, minute), 100.2, 100.5, 100, 100.2) for minute in range(30, 35)]
    bars.append(bar(at(9, 35), 99.6, 99.8, 99.1, 99.2))
    bars.append(bar(at(9, 36), 99.2, 99.4, 99.0, 99.1))
    return bars


def long_trail_armed():
    """Long or_break whose trail has ratcheted to about 104.2 by 9:37."""
    bars = [bar(at(9, m), 100, 100.2, 99.8, 100) for m in range(30, 35)]
    bars.append(bar(at(9, 35), 100.4, 101.2, 100.3, 101.0))
    bars.append(bar(at(9, 36), 101.0, 102.5, 100.9, 102.4))
    bars.append(bar(at(9, 37), 102.4, 105.0, 102.3, 104.8))
    return bars


def prefix_fixture(days=(8, 9, 10), minutes=150, symbols=(("SPY", 100.0), ("QQQ", 200.0), ("NVDA", 50.0))):
    """Deterministic 1-minute stock bars with many entries and exits on each day."""
    rng = random.Random(7)
    out = {}
    for symbol, base in symbols:
        rows = []
        for day in days:
            start = datetime(2026, 12, day, 9, 30, tzinfo=ET)
            price = base * (1 + rng.uniform(-0.01, 0.01))
            for i in range(minutes):
                drift = 0.0006 if (i // 40) % 2 == 0 else -0.0006
                o = price
                c = price * (1 + drift + rng.gauss(0, 0.0012))
                h = max(o, c) * (1 + abs(rng.gauss(0, 0.0006)))
                l = min(o, c) * (1 - abs(rng.gauss(0, 0.0006)))
                rows.append(bar(start + timedelta(minutes=i), o, h, l, c, v=rng.randint(5000, 20000)))
                price = c
        out[symbol] = rows
    return out


class LookaheadPrefixTests(unittest.TestCase):
    def test_prefix_invariance(self):
        started = _time.monotonic()
        bars = prefix_fixture()
        cutoff = datetime(2026, 12, 9, 11, 0, tzinfo=ET)
        prefix = {s: [b for b in rows if b["t"] < cutoff] for s, rows in bars.items()}
        self.assertTrue(all(b["t"] < cutoff for rows in prefix.values() for b in rows))
        self.assertLess(sum(map(len, prefix.values())), sum(map(len, bars.values())))
        costs = {"stock_slippage_pct": 0.02}
        before = run_backtest(bars=prefix, mode="stocks", costs=costs)
        after = run_backtest(bars=bars, mode="stocks", costs=costs)
        keys = ("symbol", "side", "entry_time", "exit_time", "qty", "entry", "exit", "pnl", "exit_reason")

        def closed_before(report):
            return [tuple(t[k] for k in keys) for t in report["trades"]
                    if datetime.fromisoformat(t["exit_time"]) < cutoff]

        a, b = closed_before(before), closed_before(after)
        self.assertEqual(a, b)
        self.assertGreaterEqual(len(a), 4)
        self.assertGreaterEqual(len({row[0] for row in a}), 2)
        self.assertGreaterEqual(len({row[3][:10] for row in a}), 2)
        self.assertTrue(any(datetime.fromisoformat(t["entry_time"]) >= cutoff for t in after["trades"]))
        self.assertTrue(any(datetime.fromisoformat(t["exit_time"]) >= cutoff for t in after["trades"]))
        self.assertLess(_time.monotonic() - started, 2.0)


class ConservativeExitTests(unittest.TestCase):
    def _run(self, bars, symbol="SPY", costs=None, params=None):
        return run_backtest(bars={symbol: bars}, mode="stocks", costs=costs or ZERO,
                            stock_params=params or STOCK, equity=100_000)

    def test_exit_is_ambiguous_only_when_both_levels_trade_intrabar(self):
        both = {"o": 100, "h": 120, "l": 90, "c": 110}
        self.assertTrue(exit_is_ambiguous("long", both, 95, 110))
        self.assertTrue(exit_is_ambiguous("short", both, 105, 90))
        self.assertFalse(exit_is_ambiguous("long", both, 95, None))
        self.assertFalse(exit_is_ambiguous("long", {"o": 94, "h": 120, "l": 90, "c": 95}, 95, 110))
        self.assertFalse(exit_is_ambiguous("short", {"o": 106, "h": 120, "l": 80, "c": 101}, 105, 90))
        self.assertFalse(exit_is_ambiguous("long", {"o": 100, "h": 101, "l": 90, "c": 95}, 95, 110))

    def test_same_bar_stop_and_target_marks_long_trade_ambiguous(self):
        conflict = stock_breakout()
        conflict.append(bar(at(9, 36), 101, 130, 50, 90))
        report = self._run(conflict)
        self.assertEqual(len(report["trades"]), 1)
        self.assertEqual(report["trades"][0]["exit_reason"], "stop")
        self.assertIs(report["trades"][0]["ambiguous"], True)
        self.assertEqual(report["ambiguous_exits"], 1)
        self.assertIn("ambiguous exits", render_table(report))

    def test_same_bar_stop_and_target_marks_short_trade_ambiguous(self):
        bars = short_breakdown() + [bar(at(9, 37), 99.1, 110, 80, 99)]
        report = self._run(bars, symbol="NVDA")
        trade = report["trades"][0]
        self.assertEqual(trade["side"], "short")
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertIs(trade["ambiguous"], True)
        self.assertEqual(report["ambiguous_exits"], 1)

    def test_clean_exit_is_not_ambiguous(self):
        report = self._run(stock_target_bars())
        self.assertEqual(report["trades"][0]["exit_reason"], "target")
        self.assertIs(report["trades"][0]["ambiguous"], False)
        self.assertEqual(report["ambiguous_exits"], 0)

    def test_gapped_long_stop_fills_at_open_minus_slippage(self):
        trade = self._run(stock_stop_gap_bars(), costs=SLIP_1)["trades"][0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertAlmostEqual(trade["exit"], 90 * 0.99)
        self.assertIs(trade["ambiguous"], False)

    def test_gapped_short_stop_fills_at_open_plus_slippage(self):
        bars = short_breakdown() + [bar(at(9, 37), 104, 105, 103.5, 104.5)]
        trade = self._run(bars, symbol="NVDA", costs=SLIP_1)["trades"][0]
        self.assertEqual(trade["side"], "short")
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertAlmostEqual(trade["exit"], 104 * 1.01)

    def test_gapped_trailed_long_stop_fills_at_open_minus_slippage(self):
        bars = long_trail_armed() + [bar(at(9, 38), 103.0, 103.2, 102.5, 102.8)]
        trade = self._run(bars, costs=SLIP_1, params=TRAIL)["trades"][0]
        self.assertEqual(trade["exit_reason"], "trail")
        self.assertAlmostEqual(trade["exit"], 103.0 * 0.99)

    def test_gapped_trailed_short_stop_fills_at_open_plus_slippage(self):
        bars = [bar(at(9, m), 100.2, 100.5, 100.0, 100.2) for m in range(30, 35)]
        bars.append(bar(at(9, 35), 99.6, 99.8, 99.1, 99.2))
        bars.append(bar(at(9, 36), 99.2, 99.4, 97.7, 97.8))
        bars.append(bar(at(9, 37), 97.8, 97.9, 95.2, 95.4))
        probe = self._run(bars + [bar(at(9, 38), 95.4, 96.6, 95.3, 96.4)], symbol="NVDA", params=TRAIL)
        self.assertEqual(probe["trades"][0]["exit_reason"], "trail")
        trailed_stop = probe["trades"][0]["exit"]
        gap_open = round(trailed_stop + 1.0, 2)
        bars.append(bar(at(9, 38), gap_open, gap_open + 0.3, gap_open - 0.1, gap_open + 0.2))
        trade = self._run(bars, symbol="NVDA", costs=SLIP_1, params=TRAIL)["trades"][0]
        self.assertEqual(trade["side"], "short")
        self.assertEqual(trade["exit_reason"], "trail")
        self.assertAlmostEqual(trade["exit"], gap_open * 1.01)

    def test_zero_stock_slippage_warns_and_nonzero_does_not(self):
        zero = self._run(stock_target_bars())
        self.assertTrue(zero["warnings"])
        self.assertIn("stock_slippage_pct is 0", zero["warnings"][0])
        self.assertIn("WARNING", render_table(zero))
        slipped = self._run(stock_target_bars(), costs=SLIP_1)
        self.assertEqual(slipped["warnings"], [])
        self.assertNotIn("WARNING", render_table(slipped))
        default = run_backtest(bars={"SPY": stock_target_bars()}, mode="stocks", stock_params=STOCK)
        self.assertTrue(default["warnings"])


class SensitivityAndOosTests(unittest.TestCase):
    def test_without_best_trade_removes_only_the_largest_winner(self):
        trades = [{"pnl": 100.0}, {"pnl": -40.0}, {"pnl": 300.0}, {"pnl": 50.0}, {"pnl": -10.0}]
        out = without_best_trade(trades)
        self.assertEqual(out["best_trade_pnl"], 300.0)
        self.assertAlmostEqual(out["best_trade_share_pct"], 75.0)
        self.assertEqual(out["trades"], 4)
        self.assertAlmostEqual(out["net_pnl"], 100.0)
        self.assertAlmostEqual(out["profit_factor"], 150.0 / 50.0)
        self.assertAlmostEqual(out["expectancy"], 25.0)
        self.assertEqual(len(trades), 5)

    def test_without_best_trade_handles_no_winners_and_negative_net(self):
        none = without_best_trade([{"pnl": -5.0}, {"pnl": -1.0}])
        self.assertIsNone(none["best_trade_pnl"])
        self.assertFalse(none["removed"])
        self.assertEqual(none["trades"], 2)
        losing = without_best_trade([{"pnl": 10.0}, {"pnl": -30.0}])
        self.assertEqual(losing["best_trade_pnl"], 10.0)
        self.assertIsNone(losing["best_trade_share_pct"])
        self.assertAlmostEqual(losing["net_pnl"], -30.0)

    def test_report_includes_without_best_trade(self):
        report = run_backtest(bars=prefix_fixture(days=(8,), minutes=120, symbols=(("SPY", 100.0),)),
                              mode="stocks", costs={"stock_slippage_pct": 0.02})
        out = report["without_best_trade"]
        wins = [t["pnl"] for t in report["trades"] if t["pnl"] > 0]
        self.assertGreater(len(report["trades"]), 2)
        self.assertAlmostEqual(out["best_trade_pnl"], round(max(wins), 2))
        self.assertEqual(out["trades"], len(report["trades"]) - 1)
        self.assertAlmostEqual(out["net_pnl"], round(report["overall"]["net_pnl"] - max(wins), 2), places=1)
        self.assertIn("without best trade", render_table(report))

    def test_split_frozen_oos_is_inclusive_and_partitions_every_bar(self):
        bars = prefix_fixture()
        tuning, oos = split_frozen_oos(bars, "2026-12-09", "2026-12-09")
        self.assertEqual({b["t"].day for rows in oos.values() for b in rows}, {9})
        self.assertEqual({b["t"].day for rows in tuning.values() for b in rows}, {8, 10})
        total = sum(map(len, bars.values()))
        self.assertEqual(sum(map(len, tuning.values())) + sum(map(len, oos.values())), total)
        _tuning, tail = split_frozen_oos(bars, "2026-12-10", None)
        self.assertEqual({b["t"].day for rows in tail.values() for b in rows}, {10})
        with self.assertRaises(ValueError):
            split_frozen_oos(bars)

    def test_cli_exclude_oos_and_oos_only(self):
        bars = prefix_fixture(minutes=120)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bars.json")
            payload = {s: [dict(b, t=b["t"].isoformat()) for b in rows] for s, rows in bars.items()}
            with open(path, "w") as handle:
                json.dump(payload, handle)
            reports = {}
            for label, flag in (("all", None), ("tune", "--exclude-oos"), ("oos", "--oos-only")):
                out = os.path.join(tmp, f"{label}.json")
                argv = ["--mode", "stocks", "--bars", path, "--stock-slippage-pct", "0.02", "--json", out]
                if flag:
                    argv += [flag, "--oos-start", "2026-12-10", "--oos-end", "2026-12-10"]
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    self.assertEqual(main(argv), 0)
                with open(out) as handle:
                    reports[label] = json.load(handle)
                if flag:
                    self.assertIn("out-of-sample slice", stdout.getvalue())
            tune_days = {t["entry_time"][:10] for t in reports["tune"]["trades"]}
            oos_days = {t["entry_time"][:10] for t in reports["oos"]["trades"]}
            self.assertTrue(reports["tune"]["trades"] and reports["oos"]["trades"])
            self.assertNotIn("2026-12-10", tune_days)
            self.assertEqual(oos_days, {"2026-12-10"})
            self.assertEqual(reports["tune"]["oos"]["selection"], "excluding frozen OOS")
            self.assertIsNone(reports["all"]["oos"])
            self.assertEqual(main(["--mode", "stocks", "--bars", path, "--exclude-oos"]), 2)


if __name__ == "__main__":
    unittest.main()
