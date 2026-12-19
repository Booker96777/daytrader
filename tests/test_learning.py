"""Learning loop: stats, gating, lessons, nightly review, and the risk fences around it."""
import json
import os
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import config
import learning
from crypto_agent import CryptoTrader
from crypto_risk import CryptoRisk, crypto_qty_for
from risk import shares_for
from test_crypto import FakeCrypto, RULES, account, signal

NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)


def trade(pnl, setup="momentum", symbol="BTC/USD", book="crypto", hours_ago=1.0):
    return {"book": book, "setup": setup, "symbol": symbol, "pnl": float(pnl),
            "ts": NOW - timedelta(hours=hours_ago), "side": "long", "exit_reason": "stop"}


def losers(n, setup="momentum", symbol="BTC/USD", book="crypto", start=1.0):
    return [trade(-50, setup, symbol, book, hours_ago=start + i) for i in range(n)]


class LearningEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="learn-")
        self.patches = [
            patch.object(learning, "ENABLED", True),
            patch.object(learning, "TUNING_ENABLED", True),
            patch.dict(os.environ, {"LESSONS_FILE": os.path.join(self.tmp, "lessons.json"),
                                    "LEARNING_FILE": os.path.join(self.tmp, "learning.json")}),
        ]
        for p in self.patches:
            p.start()
        learning.reset_cache()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        learning.reset_cache()

    def use(self, crypto=(), stocks=()):
        """Serve a fixed trade set through the cached snapshot."""
        trades = {"crypto": sorted(crypto, key=lambda t: t["ts"]),
                  "stocks": sorted(stocks, key=lambda t: t["ts"])}
        snap = learning.build_snapshot(trades, NOW)
        p = patch.object(learning, "snapshot", lambda now=None, force=False: snap)
        p.start()
        self.patches.append(p)
        return snap


class StatsTests(unittest.TestCase):
    def test_counts_win_rate_expectancy_profit_factor_streak(self):
        items = [trade(100, hours_ago=5), trade(-50, hours_ago=4), trade(30, hours_ago=3),
                 trade(-20, hours_ago=2), trade(-10, hours_ago=1)]
        s = learning.stats(items, NOW)
        self.assertEqual(s["trades"], 5)
        self.assertEqual(s["wins"], 2)
        self.assertAlmostEqual(s["win_rate"], 40)
        self.assertAlmostEqual(s["net_pnl"], 50)
        self.assertAlmostEqual(s["expectancy"], 10)
        self.assertAlmostEqual(s["profit_factor"], 130 / 80)
        self.assertEqual(s["streak"], -2)
        self.assertEqual(s["last_pnl"], -10)

    def test_recent_trades_weigh_more(self):
        old_win = trade(100, hours_ago=24 * 21)
        new_loss = trade(-100, hours_ago=1)
        s = learning.stats([old_win, new_loss], NOW)
        self.assertAlmostEqual(s["expectancy"], 0)
        self.assertLess(s["w_expectancy"], -50)

    def test_empty(self):
        s = learning.stats([], NOW)
        self.assertEqual(s["trades"], 0)
        self.assertIsNone(s["profit_factor"])

    def test_groups_by_setup_symbol_and_hour(self):
        items = [trade(10, "vwap", "SPY", "stocks"), trade(-5, "gap_go", "TSLA", "stocks")]
        snap = learning.build_snapshot({"stocks": items, "crypto": []}, NOW)
        keys = [r["key"] for r in snap["books"]["stocks"]["by_setup"]]
        self.assertEqual(keys, ["vwap", "gap_go"])
        self.assertEqual(len(snap["books"]["stocks"]["by_hour"]), 1)
        self.assertTrue(snap["books"]["stocks"]["by_hour"][0]["key"].endswith("ET"))


class SourceTests(unittest.TestCase):
    def test_markers_merge_partial_fills_and_skip_entries(self):
        markers = [
            {"kind": "entry", "ts": "2026-12-16T09:00:00Z", "symbol": "SOL/USD", "setup": "vwap", "pnl": None},
            {"kind": "exit", "ts": "2026-12-16T09:18:32Z", "symbol": "SOL/USD", "setup": "vwap", "pnl": -10},
            {"kind": "exit", "ts": "2026-12-16T09:18:40Z", "symbol": "SOL/USD", "setup": "vwap", "pnl": -5},
            {"kind": "exit", "ts": "2026-12-16T12:00:00Z", "symbol": "SOL/USD", "setup": "vwap", "pnl": 7},
        ]
        out = learning.from_markers(markers, "crypto")
        self.assertEqual([round(t["pnl"], 2) for t in out], [-15, 7])

    def test_each_book_uses_the_richer_source_without_double_counting(self):
        ledger = [{"asset_class": "stock", "setup": "vwap", "symbol": "SPY", "pnl": 5,
                   "closed_at": "2026-12-16T15:00:00+00:00"}] * 3
        markers = {"stocks": [{"kind": "exit", "ts": "2026-12-16T15:00:00Z", "symbol": "SPY",
                               "setup": "vwap", "pnl": 5}],
                   "crypto": [{"kind": "exit", "ts": f"2026-12-16T1{i}:00:00Z", "symbol": "BTC/USD",
                               "setup": "momentum", "pnl": -1} for i in range(4)]}
        out = learning.collect_trades(ledger_trades=ledger, markers=markers, now=NOW)
        self.assertEqual(len(out["stocks"]), 3)   # ledger had more
        self.assertEqual(len(out["crypto"]), 4)   # markers had more

    def test_lookback_drops_old_trades(self):
        ledger = [{"asset_class": "crypto", "setup": "vwap", "symbol": "BTC/USD", "pnl": 5,
                   "closed_at": (NOW - timedelta(days=90)).isoformat()}]
        out = learning.collect_trades(ledger_trades=ledger, markers={}, now=NOW)
        self.assertEqual(out["crypto"], [])


class VerdictTests(unittest.TestCase):
    def test_small_sample_is_left_alone(self):
        status, factor, _ = learning.verdict(learning.stats(losers(3), NOW), NOW)
        self.assertEqual((status, factor), ("learning", 1.0))

    def test_negative_but_not_clear_is_sized_down(self):
        s = learning.stats(losers(5), NOW)
        self.assertEqual(learning.verdict(s, NOW)[:2], ("weak", learning.WEAK_FACTOR))

    def test_clearly_losing_combo_is_paused_then_probed(self):
        s = learning.stats(losers(8, start=2), NOW)
        self.assertEqual(learning.verdict(s, NOW)[:2], ("disabled", 0.0))
        later = NOW + timedelta(hours=learning.COOLDOWN_HOURS)
        self.assertEqual(learning.verdict(s, later)[:2], ("probe", learning.PROBE_FACTOR))

    def test_winning_probe_reenables_small(self):
        items = losers(8, start=50) + [trade(40, hours_ago=1)]
        s = learning.stats(items, NOW)
        self.assertEqual(learning.verdict(s, NOW)[:2], ("weak", learning.WEAK_FACTOR))

    def test_losing_probe_pauses_again(self):
        items = losers(8, start=80) + [trade(-10, hours_ago=1)]
        s = learning.stats(items, NOW)
        self.assertEqual(learning.verdict(s, NOW)[0], "disabled")

    def test_strong(self):
        items = [trade(50 if i % 3 else -20, hours_ago=i + 1) for i in range(9)]
        self.assertEqual(learning.verdict(learning.stats(items, NOW), NOW)[0], "strong")

    def test_setup_wide_pause_covers_every_symbol(self):
        items = (losers(4, symbol="SOL/USD") + losers(4, symbol="DOGE/USD", start=10))
        g = learning.gate_from(items, "momentum", "ETH/USD", NOW)
        self.assertEqual(g["status"], "disabled")
        self.assertEqual(g["factor"], 0.0)


class RiskFenceTests(LearningEnv):
    """Learning can only shrink size and can never touch a risk knob."""

    def test_clamp_never_exceeds_one(self):
        for raw in (5, 1.0001, 1e9, -3, float("nan"), "x", None, 0.4):
            f = learning.clamp_factor(raw)
            self.assertGreaterEqual(f, 0.0)
            self.assertLessEqual(f, 1.0)

    def test_every_gate_factor_is_within_zero_and_one(self):
        rng = random.Random(7)
        for _ in range(300):
            items = [trade(rng.uniform(-200, 200), rng.choice(["vwap", "momentum"]),
                           rng.choice(["BTC/USD", "ETH/USD"]), hours_ago=rng.uniform(0, 400))
                     for _ in range(rng.randint(0, 25))]
            g = learning.gate_from(items, "vwap", "BTC/USD", NOW)
            self.assertGreaterEqual(g["factor"], 0.0)
            self.assertLessEqual(g["factor"], 1.0)

    def test_learned_size_never_beats_the_cap(self):
        acct = account(equity=50_000, cash=50_000)
        for f in (0.0, 0.25, 0.5, 1.0, 7.0):
            factor = 1.0 * learning.clamp_factor(f)
            base = crypto_qty_for(100.0, 98.5, acct, 1.0, RULES)
            got = crypto_qty_for(100.0, 98.5, acct, factor, RULES)
            self.assertLessEqual(got, base + 1e-12)
            self.assertLessEqual(got * 100.0, 50_000 * config.CRYPTO_MAX_POSITION_PCT / 100 + 1e-6)
            stock_acct = {"equity": 50_000, "buying_power": 100_000, "day_pnl": 0}
            self.assertLessEqual(shares_for(100.0, 99.0, stock_acct, factor),
                                 shares_for(100.0, 99.0, stock_acct, 1.0))

    def test_tunables_contain_no_risk_keys(self):
        for mode, knobs in learning.TUNABLES.items():
            self.assertFalse(set(knobs) & learning.RISK_KEYS, mode)

    def test_overlay_ignores_risk_keys_and_clamps(self):
        base = config.crypto_signal_params()
        tuned = {"max_stop_pct": 20, "min_stop_pct": 0.01, "target_r": 9, "max_spread_pct": 5,
                 "require_trend": False, "momentum_bars": 999, "min_rvol": 0.0}
        out = learning.apply_tuning("crypto", base, tuned)
        for key in ("max_stop_pct", "min_stop_pct", "target_r", "max_spread_pct", "require_trend"):
            self.assertEqual(out[key], base[key])
        self.assertEqual(out["momentum_bars"], learning.TUNABLES["crypto"]["momentum_bars"][2])
        self.assertGreaterEqual(out["min_rvol"], base["min_rvol"])  # tighten only

    def test_risk_constants_untouched(self):
        names = ["MAX_POSITION_PCT", "MAX_OPEN_POSITIONS", "MAX_GROSS_EXPOSURE_PCT",
                 "MAX_TRADES_PER_DAY", "DAILY_LOSS_LIMIT_PCT", "CRYPTO_MAX_POSITION_PCT",
                 "CRYPTO_MAX_OPEN_POSITIONS", "CRYPTO_MAX_GROSS_EXPOSURE_PCT",
                 "CRYPTO_MAX_TRADES_PER_DAY", "CRYPTO_DAILY_LOSS_LIMIT_PCT",
                 "CRYPTO_MIN_STOP_PCT", "CRYPTO_MAX_STOP_PCT", "LIVE"]
        before = {n: getattr(config, n) for n in names}
        snap = learning.build_snapshot({"crypto": losers(10), "stocks": losers(10, "vwap", "SPY", "stocks")}, NOW)
        learning.apply_tuning("crypto", config.crypto_signal_params(), {"min_rvol": 1.0})
        self.assertTrue(snap["gates"]["crypto"])
        self.assertEqual({n: getattr(config, n) for n in names}, before)
        self.assertFalse(config.LIVE)


class CryptoEngineTests(LearningEnv):
    def run_cycle(self):
        engine = CryptoTrader(FakeCrypto(rows=[signal("BTC/USD")]), risk=CryptoRisk(state_path=None))
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            engine.cycle(NOW)
        buys = [e for e in engine.broker.events if e[0] == "market"]
        return (buys[0][2] if buys else 0.0), logs

    def test_unknown_combo_trades_full_size(self):
        self.use(crypto=[])
        qty, _ = self.run_cycle()
        self.assertGreater(qty, 0)

    def test_weak_combo_trades_smaller_never_larger(self):
        self.use(crypto=[])
        full, _ = self.run_cycle()
        learning.reset_cache()
        self.use(crypto=losers(5))
        weak, _ = self.run_cycle()
        self.assertGreater(weak, 0)
        self.assertLessEqual(weak, full * learning.WEAK_FACTOR + 1e-9)

    def test_paused_combo_is_not_traded(self):
        self.use(crypto=losers(8))
        qty, logs = self.run_cycle()
        self.assertEqual(qty, 0)
        self.assertTrue(any(k == "crypto_declined" and "paused by learning" in d.get("why", "")
                            for k, d in logs))

    def test_learning_failure_falls_back_to_old_behaviour(self):
        def boom(now=None, force=False):
            raise RuntimeError("ledger unreadable")
        p = patch.object(learning, "snapshot", boom)
        p.start()
        self.patches.append(p)
        qty, _ = self.run_cycle()
        self.assertGreater(qty, 0)

    def test_rank_prefers_working_setups(self):
        winners = [trade(60, "vwap", "ETH/USD", hours_ago=i + 1) for i in range(9)]
        self.use(crypto=losers(5) + winners)
        sigs = [{"symbol": "BTC/USD", "setup": "momentum", "score": 90},
                {"symbol": "ETH/USD", "setup": "vwap", "score": 60},
                {"symbol": "LINK/USD", "setup": "ema_cross", "score": 70}]
        order = [s["setup"] for s in learning.rank(sigs, "crypto")]
        self.assertEqual(order, ["vwap", "ema_cross", "momentum"])


class PromptTests(LearningEnv):
    def test_block_is_compact_and_names_best_and_worst(self):
        stocks = ([trade(80, "or_break", "TQQQ", "stocks", i + 1) for i in range(5)]
                  + losers(5, "gap_go", "TSLA", "stocks"))
        self.use(stocks=stocks)
        text = learning.prompt_block("stocks")
        self.assertIn("Best setups: or_break", text)
        self.assertIn("Worst setups: gap_go", text)
        self.assertLess(len(text), 1200)

    def test_block_empty_without_trades(self):
        self.use()
        self.assertEqual(learning.prompt_block("stocks"), "")

    def test_agent_prompt_carries_the_block(self):
        from agent import Trader
        self.use(stocks=[trade(80, "or_break", "TQQQ", "stocks", i + 1) for i in range(3)])
        trader = Trader(broker=SimpleNamespace(positions=lambda: []), client=object(), books=None)
        seen = {}
        acct = {"equity": 50_000, "day_pnl": 0.0}
        with patch.object(trader, "_account", lambda positions=None: acct), \
                patch.object(trader.risk, "check_daily_loss", lambda a: False), \
                patch.object(trader, "_context", lambda a: ("snap", "news", "stops", [])), \
                patch.object(trader, "_converse", lambda clock, messages: seen.update(msg=messages[0]["content"])), \
                patch.object(trader, "_maybe_fallback", lambda clock, signals: None), \
                patch("agent.log", lambda *a, **k: None):
            trader.cycle({"now": "2026-12-17T10:00:00-05:00", "next_close": "2026-12-17T16:00:00-05:00"})
        self.assertIn("Your track record (stocks", seen["msg"])


class LessonTests(LearningEnv):
    def fake_client(self, reply):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)])
        return SimpleNamespace(messages=SimpleNamespace(create=create)), calls

    def test_parse_and_dedupe_and_cap(self):
        data = {"seen": [], "lessons": []}
        batch = [trade(-5), trade(7, "vwap")]
        parsed = learning.parse_lessons("1. Skip momentum when volume fades.\n2. VWAP reclaim worked in trend.\nnoise", batch)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(learning.add_lessons(data, parsed), 2)
        self.assertEqual(learning.add_lessons(data, [{"text": "Skip momentum when volume fades"}]), 0)
        for i in range(50):
            learning.add_lessons(data, [{"text": f"lesson number {i} alpha{i} beta{i}"}])
        self.assertEqual(len(data["lessons"]), learning.LESSONS_MAX)

    def test_distill_batches_and_never_repeats(self):
        trades = {"crypto": losers(3), "stocks": []}
        client, calls = self.fake_client("1. a one\n2. b two\n3. c three")
        self.assertEqual(learning.distill_lessons(client, "m", trades=trades), 3)
        self.assertEqual(learning.distill_lessons(client, "m", trades=trades), 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["tools"], [])
        self.assertLessEqual(calls[0]["max_tokens"], 400)
        self.assertEqual(len(learning.recent_lessons("crypto", 10)), 3)

    def test_first_run_skips_the_backlog(self):
        trades = {"crypto": losers(12), "stocks": []}
        client, calls = self.fake_client("1. x")
        learning.distill_lessons(client, "m", trades=trades)
        self.assertEqual(calls[0]["messages"][0]["content"].count("\n") - 2, learning.LESSON_BATCH - 1)


class ReviewTests(LearningEnv):
    def bars(self):
        start = NOW - timedelta(days=10)
        return {"BTC/USD": [{"t": start + timedelta(hours=i), "o": 1, "h": 1, "l": 1, "c": 1, "v": 1}
                            for i in range(240)]}

    def runner(self, base_out, better_key=None, out_gain=0.0, trades=10):
        split = NOW - timedelta(days=10) + timedelta(hours=239 * 0.7)

        def run(params):
            gain = out_gain if better_key and params.get(better_key) != self.current[better_key] else 0.0
            in_bonus = 5.0 if gain else 0.0
            rows = [{"exit_time": split - timedelta(hours=1 + i), "pnl": (10 + in_bonus) / trades}
                    for i in range(trades)]
            rows += [{"exit_time": split + timedelta(hours=1 + i), "pnl": (base_out + gain) / trades}
                     for i in range(trades)]
            return rows
        return run

    def setUp(self):
        super().setUp()
        self.base = config.crypto_signal_params()
        self.current = dict(self.base)

    def test_accepts_a_clear_out_of_sample_win(self):
        res = learning.review_mode("crypto", self.bars(), self.base, self.current,
                                   run=self.runner(100, "momentum_bars", 200))
        self.assertEqual(list(res["accepted"]), ["momentum_bars"])

    def test_rejects_a_small_out_of_sample_edge(self):
        res = learning.review_mode("crypto", self.bars(), self.base, self.current,
                                   run=self.runner(1000, "momentum_bars", 20))
        self.assertIsNone(res["accepted"])
        self.assertIn("needs", res["why"])

    def test_rejects_thin_samples(self):
        res = learning.review_mode("crypto", self.bars(), self.base, self.current,
                                   run=self.runner(100, "momentum_bars", 500, trades=3))
        self.assertIsNone(res["accepted"])

    def test_run_review_persists_logs_and_applies(self):
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            entry = learning.run_review(now=NOW, fetcher=lambda mode, symbols, days: self.bars(),
                                        runner=self.runner(100, "momentum_bars", 200))
        self.assertEqual(len(entry["results"]), 2)
        self.assertEqual(sum(1 for k, _ in logs if k == "learning_review"), 2)
        state = learning.load_state()
        self.assertIn("momentum_bars", state["tuned"]["crypto"])
        self.assertEqual(state["last_review_date"], "2026-12-17")
        params = learning.crypto_signal_params()
        self.assertNotEqual(params["momentum_bars"], self.base["momentum_bars"])
        for key in learning.RISK_KEYS & set(params):
            self.assertEqual(params[key], self.base[key])
        self.assertFalse(learning.review_due(NOW.replace(hour=22), state))

    def test_review_failure_is_logged_not_raised(self):
        def bad(*a):
            raise RuntimeError("no data")
        entry = learning.run_review(now=NOW, fetcher=bad)
        self.assertTrue(all("failed" in r["why"] for r in entry["results"]))

    def test_review_due_window(self):
        thu_4pm = datetime(2026, 12, 17, 21, 0, tzinfo=timezone.utc)   # 16:00 ET
        thu_430 = datetime(2026, 12, 17, 21, 30, tzinfo=timezone.utc)  # 16:30 ET
        sat = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc)
        self.assertFalse(learning.review_due(thu_4pm, {}))
        self.assertTrue(learning.review_due(thu_430, {}))
        self.assertFalse(learning.review_due(sat, {}))


class OutOfSampleTrackingTests(ReviewTests):
    def shifted_bars(self, days):
        return {"BTC/USD": [dict(b, t=b["t"] + timedelta(days=days)) for b in self.bars()["BTC/USD"]]}

    def review(self, shift):
        bars = self.shifted_bars(shift)
        runner = self.runner(100, "momentum_bars", 200)
        with patch("agent.log", lambda kind, **data: None):
            return learning.run_review(now=NOW + timedelta(days=shift),
                                       fetcher=lambda mode, symbols, days: bars, runner=runner)

    def test_fresh_state_has_no_used_oos_dates(self):
        self.assertEqual(learning.used_oos_dates({}, "crypto"), [])
        self.assertEqual(learning.used_oos_dates({"used_oos_dates": None}, "stocks"), [])
        self.assertEqual(learning.used_oos_dates(learning.load_state(), "stocks"), [])

    def test_review_records_oos_dates_per_mode(self):
        entry = self.review(0)
        state = learning.load_state()
        for result in entry["results"]:
            self.assertTrue(result["oos_dates"])
            self.assertEqual(state["used_oos_dates"][result["mode"]], result["oos_dates"])
        crypto = next(r for r in entry["results"] if r["mode"] == "crypto")
        self.assertEqual(list(crypto["accepted"]), ["momentum_bars"])

    def test_later_review_does_not_reuse_consumed_oos_dates(self):
        first = self.review(0)
        used_first = set(learning.load_state()["used_oos_dates"]["crypto"])
        second = self.review(1)
        crypto = next(r for r in second["results"] if r["mode"] == "crypto")
        self.assertTrue(crypto["excluded_oos_dates"])
        self.assertTrue(set(crypto["excluded_oos_dates"]) <= used_first)
        self.assertFalse(set(crypto["oos_dates"]) & used_first)
        used_second = set(learning.load_state()["used_oos_dates"]["crypto"])
        self.assertEqual(used_second, used_first | set(crypto["oos_dates"]))

    def test_review_mode_skips_acceptance_when_all_oos_dates_are_used(self):
        bars = self.bars()
        stamps = [b["t"] for b in bars["BTC/USD"]]
        start, end = min(stamps), max(stamps)
        split = start + (end - start) * 0.7
        every = sorted({t.astimezone(learning.ET).date().isoformat() for t in stamps if t >= split})
        res = learning.review_mode("crypto", bars, self.base, self.current,
                                   run=self.runner(100, "momentum_bars", 200), used_oos=every)
        self.assertIsNone(res["accepted"])
        self.assertEqual(res["oos_dates"], [])
        self.assertIn("already used", res["why"])


class VaultUntouchedTests(LearningEnv):
    def test_learning_reads_books_without_moving_the_vault(self):
        from test_virtual_books import T0, acct, fill
        from virtual_books import VirtualBooks
        books = VirtualBooks(None, env={})
        books.initialize(acct(100_000), [], now=T0)
        books.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        books.apply_fill(fill("2", "AAPL", "sell", 100, 105))
        before = json.dumps(books.state, sort_keys=True, default=str)
        with patch("virtual_books.get_books", lambda: books), \
                patch("virtual_books.enabled", lambda env=None: True):
            learning.reset_cache()
            learning.collect_trades()
            learning.public_state()
            learning.gate("stocks", "vwap", "AAPL")
        self.assertEqual(json.dumps(books.state, sort_keys=True, default=str), before)
        v = books.views([], None)["stocks"]
        self.assertAlmostEqual(v["vault_balance"], 500)
        self.assertAlmostEqual(v["trading_equity"], 50_000)


class PublicStateTests(LearningEnv):
    def test_shape(self):
        self.use(crypto=losers(8), stocks=[trade(80, "or_break", "TQQQ", "stocks", i + 1) for i in range(3)])
        out = learning.public_state()
        self.assertTrue(out["enabled"])
        self.assertEqual(out["books"]["crypto"]["gates"][0]["status"], "disabled")
        self.assertEqual(out["books"]["stocks"]["top_setups"][0]["key"], "or_break")
        json.dumps(out)

    def test_disabled(self):
        with patch.object(learning, "ENABLED", False):
            self.assertEqual(learning.public_state(), {"enabled": False})
            self.assertEqual(learning.gate("crypto", "vwap", "BTC/USD")["factor"], 1.0)


if __name__ == "__main__":
    unittest.main()
