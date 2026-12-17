"""Tests for the four stock tweaks:
1. Setup labeling & stale-lot fixes (canonical_setup, canonical_exit, replace=True, _ledger_context)
2. Noon ET cutoff for or_break entries
3. +1.5R trailing stop for or_break stock positions (long & short, live agent & backtester)
4. Confirmation + relative-weakness filter for or_break shorts
"""
import os
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import config
import learning
import market
import virtual_books
from agent import Trader
from backtest import Backtester, resolve_exit
from broker import Broker
from setup_pnl import (
    SetupLedger, canonical_exit, canonical_setup, configure_ledger,
    track_stock_order,
)

ET = ZoneInfo("America/New_York")
ZERO_COSTS = {
    "stock_commission_per_share": 0, "stock_slippage_pct": 0,
    "crypto_fee_pct": 0, "crypto_spread_pct": 0,
}


def at(hour, minute, day=10):
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


def bar(when, o, h, l, c, v=10_000):
    return {"t": when, "o": o, "h": h, "l": l, "c": c, "v": v}


class SetupLabelingTests(unittest.TestCase):
    def test_or_breakout_and_breakdown_map_to_or_break(self):
        self.assertEqual(canonical_setup(reason="TSLA OR breakout long (top signal, 74)"), "or_break")
        self.assertEqual(canonical_setup(reason="OR breakdown short, sized to remaining room"), "or_break")
        self.assertEqual(canonical_setup(reason="OR-breakout long above 272.71"), "or_break")
        self.assertEqual(canonical_setup(reason="OR-breakdown short below 260.00"), "or_break")
        self.assertEqual(canonical_setup(reason="waiting for break of day high"), "unknown")

    def test_vwap_context_mention_does_not_override_other_setups(self):
        self.assertEqual(
            canonical_setup(reason="Gap-and-go long: gap +0.32% holding, above VWAP; stop 707.32"),
            "gap_go",
        )
        self.assertEqual(
            canonical_setup(reason="EMA9/20 bearish cross below VWAP; stop 122.73 above VWAP"),
            "ema_cross",
        )
        self.assertEqual(
            canonical_setup(reason="5m opening-range breakdown short; price 704.18 below OR low and VWAP"),
            "or_break",
        )
        self.assertEqual(
            canonical_setup(reason="Opening-range breakout continuation. Cleared OR high 652.96"),
            "continuation",
        )
        self.assertEqual(
            canonical_setup(reason="VWAP reclaim long, gap-and-go confirms; stop below VWAP"),
            "vwap",
        )
        self.assertEqual(
            canonical_setup(reason="VWAP rejection short: IWM below VWAP, under OR low"),
            "vwap",
        )
        self.assertEqual(canonical_setup(reason="price holding above VWAP"), "vwap")

    def test_canonical_exit_distinguishes_stop_and_target_mentions(self):
        self.assertEqual(
            canonical_exit("Target hit: long AMD bid 497.05. Manual exit; resting stop cancelled"),
            "target",
        )
        self.assertEqual(
            canonical_exit("Stop hit at 374.19; target was 390.76"),
            "stop",
        )
        self.assertEqual(canonical_exit("trail stop hit"), "trail")

    def test_stale_lot_is_replaced_on_fresh_open_from_flat(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = configure_ledger(os.path.join(tmp, "pnl.json"))
            t1 = datetime(2026, 12, 15, 14, 42, tzinfo=timezone.utc)
            t2 = datetime(2026, 12, 17, 14, 47, tzinfo=timezone.utc)
            # Simulate Dec 15 open whose resting broker stop closed it without record_close
            ledger.record_open(
                symbol="TSLA", asset_class="stock", side="long", qty=28, entry=378.5,
                stop=376.5, reason="TSLA old Dec 15 text", opened_at=t1,
            )
            # Dec 17 fresh open from flat (held=None) must NOT average or keep Dec 15 text
            track_stock_order(
                "open", "TSLA", 32, "buy", 380.0, 374.19, 390.0,
                "OR breakout long Dec 17 fresh", held=None,
            )
            lot = ledger.opens["stock:TSLA"]
            self.assertEqual(lot["setup"], "or_break")
            self.assertEqual(lot["reason"], "OR breakout long Dec 17 fresh")
            self.assertAlmostEqual(lot["entry"], 380.0)
            self.assertAlmostEqual(lot["qty"], 32.0)
            self.assertAlmostEqual(lot["initial_stop"], 374.19)

    def test_ledger_context_does_not_stamp_target_onto_new_reentry(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = configure_ledger(os.path.join(tmp, "pnl.json"))
            t_open1 = datetime(2026, 12, 17, 14, 35, tzinfo=timezone.utc)
            t_close1 = datetime(2026, 12, 17, 14, 47, tzinfo=timezone.utc)
            t_open2 = datetime(2026, 12, 17, 14, 50, tzinfo=timezone.utc)
            ledger.record_open(
                symbol="SPY", asset_class="stock", side="long", qty=17, entry=706.4,
                stop=705.69, reason="OR breakout first", opened_at=t_open1,
            )
            ledger.record_close(
                symbol="SPY", asset_class="stock", qty=17, exit_price=709.1,
                reason="target", closed_at=t_close1,
            )
            # Re-entry 3 minutes later (within the 15-minute window of close1)
            ledger.record_open(
                symbol="SPY", asset_class="stock", side="long", qty=17, entry=710.0,
                stop=706.97, reason="OR breakout second", opened_at=t_open2, replace=True,
            )
            setup, reason = virtual_books._ledger_context(
                "stocks", "SPY", t_open2 + timedelta(seconds=2))
            self.assertEqual(setup, "or_break")
            self.assertEqual(reason, "OR breakout second")

    def test_vwap_stays_zero_under_kelly_with_negative_in_sample(self):
        base = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)
        trades = []
        for i in range(10):
            trades.append({
                "ts": base + timedelta(minutes=i), "pnl": -50.0,
                "notional": 10_000.0, "equity": 50_000.0, "setup": "vwap",
            })
        for i in range(5):
            trades.append({
                "ts": base + timedelta(hours=2, minutes=i), "pnl": 40.0,
                "notional": 10_000.0, "equity": 50_000.0, "setup": "vwap",
            })
        verdict = learning.kelly_verdict(trades, "stocks")
        self.assertEqual(verdict["status"], "no_edge")
        self.assertEqual(verdict["multiplier"], 0.0)


class NoonCutoffTests(unittest.TestCase):
    def test_signals_for_blocks_or_break_at_and_after_noon_et(self):
        bars = [bar(at(9, m), 100, 100.5, 99.5, 100) for m in range(30, 35)]
        params = {
            "allow_near": True, "near_pct": 0.3, "near_size": 0.5,
            "min_rvol": 0, "min_rvol_near": 0, "opening_range_minutes": 5,
            "or_break_cutoff": time(12, 0),
        }
        # 11:59 ET: allowed
        b_1159 = bars + [bar(at(11, 59), 100.6, 101.0, 100.5, 100.9)]
        s_1159 = market.summarize(b_1159, None, now=at(11, 59), opening_range_minutes=5)
        sigs_before = market.signals_for("SPY", b_1159, s_1159, params, now=at(11, 59))
        self.assertTrue(any(s["setup"] == "or_break" and s["side"] == "long" for s in sigs_before))

        # 12:00 ET: blocked
        b_1200 = b_1159 + [bar(at(12, 0), 100.9, 101.2, 100.8, 101.1)]
        s_1200 = market.summarize(b_1200, None, now=at(12, 0), opening_range_minutes=5)
        sigs_noon = market.signals_for("SPY", b_1200, s_1200, params, now=at(12, 0))
        self.assertFalse(any(s["setup"] == "or_break" for s in sigs_noon))

        # 14:12 ET: blocked
        b_1412 = b_1200 + [bar(at(14, 12), 101.1, 101.5, 101.0, 101.4)]
        s_1412 = market.summarize(b_1412, None, now=at(14, 12), opening_range_minutes=5)
        sigs_late = market.signals_for("SPY", b_1412, s_1412, params, now=at(14, 12))
        self.assertFalse(any(s["setup"] == "or_break" for s in sigs_late))

    def test_agent_blocks_direct_or_break_order_at_or_after_noon(self):
        class MiniBroker:
            def __init__(self):
                self.orders = []
            def positions(self): return []
            def account(self):
                return {
                    "equity": 50_000, "buying_power": 100_000, "day_pnl": 0, "day_pnl_pct": 0,
                    "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
                    "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
                }
            def quote(self, symbol): return {"bid": 100.0, "ask": 100.1}
            def market_order(self, symbol, qty, side, stop=None, intent="open"):
                self.orders.append((symbol, qty, side, stop, intent))
                return {"order_id": "1", "status": "accepted"}

        broker = MiniBroker()
        trader = Trader(broker=broker, client=object(), books=None)
        with patch("agent.log"):
            trader._cycle_now = at(12, 0)
            blocked = trader.place_order({
                "symbol": "AAPL", "qty": 10, "side": "buy", "stop": 99.0, "target": 102.0,
                "reason": "5m opening-range breakout long",
            })
            self.assertIn("blocked", blocked)
            self.assertIn("12:00", blocked["blocked"])
            self.assertEqual(broker.orders, [])

            # Non-or_break at 12:30 is still allowed
            trader._cycle_now = at(12, 30)
            ok = trader.place_order({
                "symbol": "AAPL", "qty": 10, "side": "buy", "stop": 99.0, "target": 102.0,
                "reason": "Momentum long break of 5-bar high",
            })
            self.assertTrue(ok.get("submitted"))
            self.assertEqual(len(broker.orders), 1)


class TrailingStopTests(unittest.TestCase):
    def test_ratchet_stock_stop_long_and_short(self):
        # Long: entry 100, stop 98 -> 1R = 2.0, arms at 103.0 (+1.5R)
        plan = {"side": "long", "entry": 100.0, "stop": 98.0, "initial_stop": 98.0, "initial_risk": 2.0}
        market.ratchet_stock_stop(plan, 102.9, arm_r=1.5, trail_r=1.0)
        self.assertEqual(plan["stop"], 98.0)  # not armed yet

        market.ratchet_stock_stop(plan, 103.0, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(plan["stop"], 101.0)  # +0.5R locked in

        market.ratchet_stock_stop(plan, 106.0, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(plan["stop"], 104.0)  # +2.0R locked in

        # Pullback never loosens stop
        market.ratchet_stock_stop(plan, 104.5, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(plan["stop"], 104.0)

        # Short: entry 100, stop 102 -> 1R = 2.0, arms at 97.0 (+1.5R)
        splan = {"side": "short", "entry": 100.0, "stop": 102.0, "initial_stop": 102.0, "initial_risk": 2.0}
        market.ratchet_stock_stop(splan, 97.1, arm_r=1.5, trail_r=1.0)
        self.assertEqual(splan["stop"], 102.0)

        market.ratchet_stock_stop(splan, 97.0, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(splan["stop"], 99.0)  # +0.5R locked in

        market.ratchet_stock_stop(splan, 94.0, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(splan["stop"], 96.0)  # +2.0R locked in

        # Bounce never loosens short stop
        market.ratchet_stock_stop(splan, 95.5, arm_r=1.5, trail_r=1.0)
        self.assertAlmostEqual(splan["stop"], 96.0)

    def test_agent_trails_or_break_stop_and_recovers_after_restart(self):
        class TrailBroker:
            def __init__(self):
                self._positions = []
                self.replaced = []
            def positions(self): return list(self._positions)
            def account(self):
                return {
                    "equity": 50_000, "buying_power": 100_000, "day_pnl": 0, "day_pnl_pct": 0,
                    "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
                    "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
                }
            def quote(self, symbol): return {"bid": 100.0, "ask": 100.0}
            def market_order(self, symbol, qty, side, stop=None, intent="open"):
                return {"order_id": "open-1", "status": "accepted"}
            def replace_stop(self, symbol, qty, side, stop):
                self.replaced.append((symbol, qty, side, stop))
                return {"order_id": "stop-2", "status": "accepted"}

        with tempfile.TemporaryDirectory() as tmp:
            ledger = configure_ledger(os.path.join(tmp, "pnl.json"))
            broker = TrailBroker()
            trader = Trader(broker=broker, client=object(), books=None)
            with patch("agent.log"):
                trader._cycle_now = at(9, 40)
                res = trader.place_order({
                    "symbol": "SPY", "qty": 10, "side": "buy", "stop": 98.0, "target": 103.0,
                    "reason": "OR breakout long",
                })
                self.assertTrue(res["submitted"])
                broker._positions = [{
                    "symbol": "SPY", "qty": 10, "side": "long", "asset_class": "us_equity",
                    "avg_entry": 100.0, "price": 102.5,
                }]
                trader._manage_or_break_trails()
                self.assertEqual(broker.replaced, [])

                # Price reaches +2.0R (104.0) -> stop trails to 102.0
                broker._positions[0]["price"] = 104.0
                trader._manage_or_break_trails()
                self.assertEqual(broker.replaced, [("SPY", 10, "sell", 102.0)])
                self.assertAlmostEqual(trader.risk.stops["SPY"], 102.0)
                # Ledger preserves initial_stop=98.0 while updating stop=102.0
                lot = ledger.opens["stock:SPY"]
                self.assertAlmostEqual(lot["stop"], 102.0)
                self.assertAlmostEqual(lot["initial_stop"], 98.0)

                # Simulate restart: clear in-memory _trail_plans, recover from ledger, push to +3.0R
                trader._trail_plans.clear()
                broker._positions[0]["price"] = 106.0
                trader._manage_or_break_trails()
                self.assertEqual(broker.replaced[-1], ("SPY", 10, "sell", 104.0))

    def test_backtester_or_break_trail_lets_winner_run_past_1_5r(self):
        bars = [bar(at(9, m), 100, 100.2, 99.8, 100) for m in range(30, 35)]
        bars.append(bar(at(9, 35), 100.4, 101.2, 100.3, 101.0))  # breakout signal (entry ~101, stop 100.2, 1R=0.8)
        bars.append(bar(at(9, 36), 101.0, 102.5, 100.9, 102.4))  # +1.875R -> arms trail at 101.7
        bars.append(bar(at(9, 37), 102.4, 105.0, 102.3, 104.8))  # +5.0R -> ratchets trail to 104.2
        bars.append(bar(at(9, 38), 104.8, 104.9, 103.5, 103.8))  # hits trailed stop at 104.2
        params = {
            "allow_near": False, "near_pct": 0.1, "near_size": 0.5, "momentum_bars": 30,
            "min_rvol": 0, "min_rvol_near": 0, "opening_range_minutes": 5,
            "extension_full": 50, "extension_near": 50, "gap_min_pct": 50, "gap_window_minutes": 1,
            "or_break_trail": True, "or_break_trail_arm_r": 1.5, "or_break_trail_offset_r": 1.0,
        }
        report = Backtester(bars={"SPY": bars}, mode="stocks", costs=ZERO_COSTS, stock_params=params).run()
        self.assertEqual(len(report["trades"]), 1)
        t = report["trades"][0]
        self.assertEqual(t["setup"], "or_break")
        self.assertEqual(t["exit_reason"], "trail")
        self.assertGreater(t["r_multiple"], 3.0)


class ShortBreakFilterTests(unittest.TestCase):
    def _down_bars(self, count_below):
        bars = [bar(at(9, m), 100.2, 100.5, 100.0, 100.2) for m in range(30, 35)]
        for i in range(count_below):
            bars.append(bar(at(9, 35 + i), 99.7 - i * 0.2, 99.9 - i * 0.2, 99.3 - i * 0.2, 99.5 - i * 0.2))
        return bars

    def test_short_requires_confirmation_and_relative_weakness(self):
        params = {
            "allow_near": True, "near_pct": 0.3, "near_size": 0.5,
            "min_rvol": 0, "min_rvol_near": 0, "opening_range_minutes": 5,
            "or_short_confirm_bars": 2, "or_short_require_rw": True, "or_short_min_rw_pct": 0.0,
        }
        # Only 1 bar below OR low -> blocked even when weaker than market
        b1 = self._down_bars(1)
        s1 = market.summarize(b1, None, now=at(9, 35), opening_range_minutes=5)
        sigs1 = market.signals_for("MSFT", b1, s1, params, now=at(9, 35), benchmark_change_pct=0.2)
        self.assertFalse(any(s["setup"] == "or_break" and s["side"] == "short" for s in sigs1))

        # 2 bars below OR low, but MSFT (-0.9%) is STRONGER than market (-1.5%) -> blocked
        b2 = self._down_bars(2)
        s2 = market.summarize(b2, None, now=at(9, 36), opening_range_minutes=5)
        sigs_strong = market.signals_for("MSFT", b2, s2, params, now=at(9, 36), benchmark_change_pct=-1.5)
        self.assertFalse(any(s["setup"] == "or_break" and s["side"] == "short" for s in sigs_strong))

        # 2 bars below OR low AND MSFT (-0.9%) is WEAKER than market (-0.2%) -> allowed!
        sigs_weak = market.signals_for("MSFT", b2, s2, params, now=at(9, 36), benchmark_change_pct=-0.2)
        or_shorts = [s for s in sigs_weak if s["setup"] == "or_break" and s["side"] == "short"]
        self.assertEqual(len(or_shorts), 1)
        self.assertEqual(or_shorts[0]["quality"], "full")

        # SPY itself cannot be shorted while green from open
        s_spy_green = dict(s2, change_pct=0.15)
        self.assertFalse(market.or_short_relative_weakness("SPY", s_spy_green, 0.15))
        s_spy_red = dict(s2, change_pct=-0.35)
        self.assertTrue(market.or_short_relative_weakness("SPY", s_spy_red, -0.35))

    def test_agent_gate_blocks_or_break_short_without_relative_weakness(self):
        class MiniBroker:
            def positions(self): return []
            def account(self):
                return {
                    "equity": 50_000, "buying_power": 100_000, "day_pnl": 0, "day_pnl_pct": 0,
                    "shorting_enabled": True, "multiplier": 4, "pattern_day_trader": False,
                    "daytrade_count": 0, "trading_blocked": False, "account_blocked": False,
                }
            def asset_info(self, symbol):
                return {"tradable": True, "shortable": True, "easy_to_borrow": True, "marginable": True}
            def quote(self, symbol): return {"bid": 100.0, "ask": 100.1}
            def market_order(self, *a, **k): raise AssertionError("should not submit")

        trader = Trader(broker=MiniBroker(), client=object(), books=None)
        trader._cycle_now = at(9, 45)
        trader._benchmark_change_pct = -0.8
        trader._snapshot_by_symbol = {"MSFT": {"symbol": "MSFT", "change_pct": -0.2}}
        with patch("agent.log"):
            res = trader.place_order({
                "symbol": "MSFT", "qty": 10, "side": "sell", "stop": 101.0, "target": 98.5,
                "reason": "OR breakdown short",
            })
        self.assertIn("blocked", res)
        self.assertIn("relative weakness", res["blocked"])


if __name__ == "__main__":
    unittest.main()
