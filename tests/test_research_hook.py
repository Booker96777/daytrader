"""Research-bias and event-avoidance hook: schema, persistence, expiry, auth,
blackouts, avoid list, and shrink-only sizing for stocks and crypto."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as dashboard
import research
from agent import Trader
from crypto_agent import CryptoTrader
from crypto_risk import CryptoRisk

from tests.test_crypto import FakeCrypto, crypto_pos, signal
from tests.test_session import FakeBroker

NOW = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)  # 10:00 ET


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _Files(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="research-test-")
        self.env = patch.dict(os.environ, {
            "RESEARCH_BRIEF_FILE": os.path.join(self.tmp, "research_brief.json"),
            "RESEARCH_ACTIONS_FILE": os.path.join(self.tmp, "research_actions.jsonl"),
        })
        self.env.start()
        research._CACHE.update(path=None)

    def tearDown(self):
        self.env.stop()
        research._CACHE.update(path=None)

    def put(self, payload, now=NOW):
        brief = research.normalize_brief(payload, now=now)
        research.save_brief(brief)
        return brief


class SchemaTests(_Files):
    def test_defaults(self):
        b = research.normalize_brief({"generated_at": iso(NOW), "summary": "hi"}, now=NOW)
        self.assertEqual(b["source"], "research-bot")
        self.assertEqual(b["expires_at"], iso(NOW + timedelta(hours=24)))
        self.assertEqual(b["macro_blackouts"], [])
        self.assertEqual(b["avoid_symbols"], [])
        self.assertEqual(b["symbol_bias"], {})

    def test_missing_generated_at_defaults_to_now(self):
        b = research.normalize_brief({}, now=NOW)
        self.assertEqual(b["generated_at"], iso(NOW))
        self.assertEqual(b["expires_at"], iso(NOW + timedelta(hours=24)))

    def test_et_offset_is_normalized_to_utc(self):
        b = research.normalize_brief({"generated_at": "2026-12-18T10:00:00-05:00"})
        self.assertEqual(b["generated_at"], "2026-12-18T15:00:00Z")

    def test_blackout_defaults_to_both_books_and_symbols_are_canonical(self):
        b = research.normalize_brief({
            "generated_at": iso(NOW),
            "macro_blackouts": [{"start": iso(NOW), "end": iso(NOW + timedelta(hours=1)), "label": "CPI"}],
            "avoid_symbols": [{"symbol": "nvda", "reason": "earnings"}, "solusd"],
            "symbol_bias": {"btc-usd": "bullish", "aapl": {"bias": "Bearish", "note": "downgrade"}},
        })
        self.assertEqual(b["macro_blackouts"][0]["books"], ["stocks", "crypto"])
        self.assertEqual([a["symbol"] for a in b["avoid_symbols"]], ["NVDA", "SOL/USD"])
        self.assertEqual(b["symbol_bias"]["BTC/USD"]["bias"], "bullish")
        self.assertEqual(b["symbol_bias"]["BTC/USD"]["size_mult"], 1.0)
        self.assertEqual(b["symbol_bias"]["BTC/USD"]["opposing_mult"], 0.5)
        self.assertEqual(b["symbol_bias"]["AAPL"]["note"], "downgrade")

    def test_multipliers_are_clamped_to_unit_interval(self):
        b = research.normalize_brief({"symbol_bias": {
            "NVDA": {"bias": "bullish", "size_mult": 2.0, "opposing_mult": 5},
            "AMD": {"bias": "bearish", "size_mult": -3},
        }}, now=NOW)
        self.assertEqual(b["symbol_bias"]["NVDA"]["size_mult"], 1.0)
        self.assertEqual(b["symbol_bias"]["NVDA"]["opposing_mult"], 1.0)
        self.assertEqual(b["symbol_bias"]["AMD"]["size_mult"], 0.0)

    def test_invalid_payloads_are_rejected(self):
        bad = [
            [],
            {"generated_at": "yesterday"},
            {"generated_at": iso(NOW), "expires_at": iso(NOW - timedelta(hours=1))},
            {"macro_blackouts": [{"start": iso(NOW)}]},
            {"macro_blackouts": [{"start": iso(NOW), "end": iso(NOW + timedelta(hours=1)), "books": ["forex"]}]},
            {"avoid_symbols": [{"reason": "no symbol"}]},
            {"symbol_bias": {"NVDA": {"bias": "sideways"}}},
            {"symbol_bias": {"NVDA": {"bias": "bullish", "size_mult": "big"}}},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                with self.assertRaises(research.ResearchError):
                    research.normalize_brief(payload, now=NOW)


class PersistenceExpiryTests(_Files):
    def test_round_trip(self):
        saved = self.put({"generated_at": iso(NOW), "summary": "calm"})
        with open(research.brief_path()) as f:
            self.assertEqual(json.load(f), saved)
        self.assertEqual(research.active_brief(NOW + timedelta(hours=1)), saved)
        self.assertTrue(research.clear_brief())
        self.assertIsNone(research.load_brief()[0])
        self.assertFalse(research.clear_brief())

    def test_default_path_uses_data_dir(self):
        with patch.dict(os.environ, {"RESEARCH_BRIEF_FILE": "", "DATA_DIR": self.tmp}):
            self.assertEqual(research.brief_path(), os.path.join(self.tmp, "research_brief.json"))

    def test_missing_brief_is_noop(self):
        self.assertIsNone(research.active_brief(NOW))
        v = research.entry_decision("stocks", "NVDA", "long", NOW)
        self.assertTrue(v["allow"])
        self.assertEqual(v["mult"], 1.0)
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "buy", NOW), (10, None))

    def test_expired_after_24h_is_noop(self):
        self.put({"generated_at": iso(NOW), "avoid_symbols": [{"symbol": "NVDA"}]})
        self.assertFalse(research.entry_decision("stocks", "NVDA", "long", NOW + timedelta(hours=23))["allow"])
        later = NOW + timedelta(hours=24, minutes=1)
        self.assertIsNone(research.active_brief(later))
        self.assertTrue(research.entry_decision("stocks", "NVDA", "long", later)["allow"])
        self.assertTrue(research.status(later)["expired"])

    def test_past_expires_at_is_noop(self):
        self.put({"generated_at": iso(NOW), "expires_at": iso(NOW + timedelta(hours=2)),
                  "symbol_bias": {"NVDA": {"bias": "bullish", "size_mult": 0.2}}})
        self.assertEqual(research.entry_decision("stocks", "NVDA", "long", NOW + timedelta(hours=1))["mult"], 0.2)
        self.assertEqual(research.entry_decision("stocks", "NVDA", "long", NOW + timedelta(hours=3))["mult"], 1.0)

    def test_corrupt_brief_is_noop(self):
        with open(research.brief_path(), "w") as f:
            f.write("{not json")
        research._CACHE.update(path=None)
        brief, err = research.load_brief()
        self.assertIsNone(brief)
        self.assertTrue(err)
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "buy", NOW), (10, None))
        self.assertEqual(research.prompt_block("stocks", NOW), "")


class BlackoutTests(_Files):
    def setUp(self):
        super().setUp()
        self.put({"generated_at": iso(NOW), "macro_blackouts": [
            {"start": iso(NOW), "end": iso(NOW + timedelta(minutes=30)), "label": "FOMC", "books": ["stocks"]},
        ]})

    def test_blocks_inside_window_only_for_listed_book(self):
        v = research.entry_decision("stocks", "SPY", "long", NOW + timedelta(minutes=5))
        self.assertFalse(v["allow"])
        self.assertIn("FOMC", v["detail"])
        self.assertTrue(research.entry_decision("crypto", "BTC/USD", "long", NOW + timedelta(minutes=5))["allow"])

    def test_allows_outside_window(self):
        self.assertTrue(research.entry_decision("stocks", "SPY", "long", NOW - timedelta(minutes=1))["allow"])
        self.assertTrue(research.entry_decision("stocks", "SPY", "long", NOW + timedelta(minutes=30))["allow"])


class AvoidTests(_Files):
    def test_avoid_matches_stock_and_crypto_case_insensitively(self):
        self.put({"generated_at": iso(NOW), "avoid_symbols": [
            {"symbol": "nvda", "reason": "earnings tonight"},
            {"symbol": "solusd", "reason": "exploit news"},
            {"symbol": "ETH/USD", "reason": "short window", "expires_at": iso(NOW + timedelta(hours=1))},
        ]})
        self.assertFalse(research.entry_decision("stocks", "NVDA", "short", NOW)["allow"])
        self.assertFalse(research.entry_decision("crypto", "SOL/USD", "long", NOW)["allow"])
        self.assertTrue(research.entry_decision("stocks", "AAPL", "long", NOW)["allow"])
        self.assertFalse(research.entry_decision("crypto", "ETH/USD", "long", NOW)["allow"])
        self.assertTrue(research.entry_decision("crypto", "ETH/USD", "long", NOW + timedelta(hours=2))["allow"])


class BiasTests(_Files):
    def test_never_above_one_even_if_payload_asks_for_two(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {
            "NVDA": {"bias": "bullish", "size_mult": 2.0, "opposing_mult": 3.0}}})
        for side in ("long", "short"):
            v = research.entry_decision("stocks", "NVDA", side, NOW)
            self.assertLessEqual(v["mult"], 1.0)
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "buy", NOW)[0], 10)
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "sell", NOW)[0], 10)

    def test_aligned_long_is_tagged_and_aligned_shrink_applies(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {
            "NVDA": {"bias": "bullish", "note": "beat and raise"},
            "AMD": {"bias": "bearish", "size_mult": 0.5}}})
        v = research.entry_decision("stocks", "NVDA", "long", NOW)
        self.assertEqual((v["mult"], v["action"]), (1.0, "tagged"))
        qty, why = research.apply_stock_entry("NVDA", 10, "buy", NOW)
        self.assertEqual((qty, why), (10, None))
        acts = research.recent_actions()
        self.assertEqual(acts[-1]["action"], "tagged")
        self.assertIn("beat and raise", acts[-1]["detail"])
        self.assertEqual(research.apply_stock_entry("AMD", 10, "sell", NOW), (5, None))

    def test_opposing_direction_shrinks_by_default_half(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {"NVDA": {"bias": "bearish"}}})
        self.assertEqual(research.entry_decision("stocks", "NVDA", "long", NOW)["mult"], 0.5)
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "buy", NOW), (5, None))
        self.assertEqual(research.recent_actions()[-1]["action"], "shrunk")
        # aligned short keeps full size
        self.assertEqual(research.apply_stock_entry("NVDA", 10, "sell", NOW), (10, None))

    def test_opposing_mult_zero_skips_and_logs(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {
            "AAPL": {"bias": "bullish", "opposing_mult": 0.0}}})
        qty, why = research.apply_stock_entry("AAPL", 10, "sell", NOW)
        self.assertIsNotNone(why)
        self.assertIn("Research", why)
        last = research.recent_actions()[-1]
        self.assertEqual((last["action"], last["book"], last["symbol"]), ("blocked", "stocks", "AAPL"))

    def test_opposing_uses_min_of_size_and_opposing(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {
            "AAPL": {"bias": "bullish", "size_mult": 0.3, "opposing_mult": 0.8}}})
        self.assertEqual(research.entry_decision("stocks", "AAPL", "short", NOW)["mult"], 0.3)

    def test_shrink_below_one_share_blocks(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {"AAPL": {"bias": "bullish", "size_mult": 0.1}}})
        qty, why = research.apply_stock_entry("AAPL", 5, "buy", NOW)
        self.assertIsNotNone(why)

    def test_prompt_block_has_summary_and_notes(self):
        self.put({"generated_at": iso(NOW), "summary": "Risk-off into CPI",
                  "symbol_bias": {"NVDA": {"bias": "bearish", "note": "guidance cut"}}})
        text = research.prompt_block("stocks", NOW)
        self.assertIn("Risk-off into CPI", text)
        self.assertIn("guidance cut", text)


class StockEngineTests(_Files):
    def trader(self, positions=None):
        broker = FakeBroker(positions or [])
        t = Trader(broker=broker, client=object())
        t._cycle_now = NOW
        return t, broker

    def test_blackout_blocks_new_entry_but_not_exit(self):
        self.put({"generated_at": iso(NOW - timedelta(minutes=5)), "macro_blackouts": [
            {"start": iso(NOW - timedelta(minutes=5)), "end": iso(NOW + timedelta(minutes=25)),
             "label": "CPI", "books": ["stocks"]}]})
        t, broker = self.trader()
        out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
        self.assertIn("blocked", out)
        self.assertIn("CPI", out["blocked"])
        self.assertEqual(broker.events, [])
        self.assertEqual(research.recent_actions()[-1]["action"], "blocked")

        t, broker = self.trader([{"symbol": "SPY", "qty": 10, "side": "long",
                                  "market_value": 1000, "price": 100}])
        out = t.place_order({"symbol": "SPY", "qty": 10, "side": "sell", "reason": "target"})
        self.assertTrue(out["submitted"])
        self.assertEqual(out["intent"], "close")

    def test_avoid_blocks_entry_and_logs(self):
        self.put({"generated_at": iso(NOW), "avoid_symbols": [{"symbol": "nvda", "reason": "earnings"}]})
        t, broker = self.trader()
        with patch("agent.log") as log:
            out = t.place_order({"symbol": "NVDA", "qty": 10, "side": "buy", "stop": 99, "reason": "or_break"})
        self.assertIn("avoid", out["blocked"])
        self.assertEqual(broker.events, [])
        kinds = [c.args[0] for c in log.call_args_list]
        self.assertIn("research_action", kinds)
        self.assertIn("blocked", kinds)

    def test_bias_shrinks_order_quantity(self):
        self.put({"generated_at": iso(NOW), "symbol_bias": {"SPY": {"bias": "bearish"}}})
        t, broker = self.trader()
        out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
        self.assertTrue(out["submitted"])
        self.assertEqual(broker.events[0][2], 5)
        last = research.recent_actions()[-1]
        self.assertEqual((last["action"], last["qty_before"], last["qty_after"]), ("shrunk", 10, 5))

    def test_no_brief_leaves_orders_unchanged(self):
        t, broker = self.trader()
        out = t.place_order({"symbol": "SPY", "qty": 10, "side": "buy", "stop": 99, "reason": "vwap"})
        self.assertTrue(out["submitted"])
        self.assertEqual(broker.events[0][2], 10)


class CryptoEngineTests(_Files):
    patches_cfg = None

    def setUp(self):
        super().setUp()
        self.patches = [
            patch("config.CRYPTO_WATCHLIST", ["BTC/USD", "ETH/USD"]),
            patch("config.CRYPTO_MAX_POSITION_PCT", 25),
            patch("config.CRYPTO_MAX_OPEN_POSITIONS", 8),
            patch("config.CRYPTO_MAX_GROSS_EXPOSURE_PCT", 150),
            patch("config.CRYPTO_MAX_TRADES_PER_DAY", 30),
            patch("config.CRYPTO_DAILY_LOSS_LIMIT_PCT", 5),
            patch("config.CRYPTO_ENTRIES_PER_CYCLE", 2),
            patch("config.CRYPTO_MIN_NOTIONAL", 1),
            patch("config.CRYPTO_ENABLED", True),
            patch("agent.log"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        super().tearDown()

    def trader(self, rows=None, positions=None):
        broker = FakeCrypto(positions, rows)
        return CryptoTrader(broker, risk=CryptoRisk(state_path=None)), broker

    def buys(self, broker):
        return [e for e in broker.events if e[0] == "market"]

    def test_baseline_opens_btc(self):
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        self.assertEqual(len(self.buys(broker)), 1)
        self.base_qty = self.buys(broker)[0][2]

    def test_blackout_blocks_crypto_entry(self):
        self.put({"generated_at": iso(NOW - timedelta(minutes=1)), "macro_blackouts": [
            {"start": iso(NOW - timedelta(minutes=1)), "end": iso(NOW + timedelta(minutes=30)),
             "label": "CPI", "books": ["crypto"]}]})
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        self.assertEqual(self.buys(broker), [])
        self.assertEqual(research.recent_actions()[-1]["book"], "crypto")

    def test_avoid_blocks_crypto_pair(self):
        self.put({"generated_at": iso(NOW), "avoid_symbols": [{"symbol": "btcusd", "reason": "hack"}]})
        t, broker = self.trader([signal("BTC/USD"), signal("ETH/USD", entry=50)])
        t.cycle(NOW)
        self.assertEqual([e[1] for e in self.buys(broker)], ["ETH/USD"])

    def test_blackout_does_not_block_crypto_stop_exit(self):
        self.put({"generated_at": iso(NOW - timedelta(minutes=1)), "macro_blackouts": [
            {"start": iso(NOW - timedelta(hours=1)), "end": iso(NOW + timedelta(hours=1)),
             "label": "CPI", "books": ["crypto"]}]})
        held = [crypto_pos("BTC/USD", 0.2, 100)]
        held[0]["price"] = 90
        t, broker = self.trader([], held)
        t.risk.day = NOW.date()
        t.risk.plans["BTC/USD"] = {"entry": 100, "stop": 95, "initial_stop": 95, "initial_risk": 5,
                                   "target": 120, "peak": 100, "qty": 0.2, "resting_stop": None}
        t.cycle(NOW)
        self.assertIn(("close", "BTC/USD"), broker.events)

    def test_bearish_bias_halves_crypto_long(self):
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        base = self.buys(broker)[0][2]
        self.put({"generated_at": iso(NOW), "symbol_bias": {"BTC/USD": {"bias": "bearish"}}})
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        self.assertAlmostEqual(self.buys(broker)[0][2], base * 0.5, places=6)
        self.assertEqual(research.recent_actions()[-1]["action"], "shrunk")

    def test_bullish_bias_cannot_raise_crypto_size(self):
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        base = self.buys(broker)[0][2]
        self.put({"generated_at": iso(NOW), "symbol_bias": {"BTC/USD": {"bias": "bullish", "size_mult": 2.0}}})
        t, broker = self.trader([signal("BTC/USD")])
        t.cycle(NOW)
        self.assertAlmostEqual(self.buys(broker)[0][2], base, places=9)
        self.assertEqual(research.recent_actions()[-1]["action"], "tagged")


class ApiTests(_Files):
    def setUp(self):
        super().setUp()
        self.client = dashboard.app.test_client()

    def post(self, payload, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        return self.client.post("/api/research", json=payload, headers=headers)

    def test_fail_closed_when_token_unset(self):
        for env in ({}, {"RESEARCH_API_TOKEN": ""}, {"RESEARCH_API_TOKEN": "   "}):
            with patch.dict(os.environ, {"RESEARCH_API_TOKEN": "", **env}):
                self.assertEqual(self.post({"summary": "x"}, token="anything").status_code, 503)
                self.assertEqual(self.client.delete("/api/research").status_code, 503)
        self.assertFalse(os.path.exists(research.brief_path()))

    def test_wrong_or_missing_token_is_401(self):
        with patch.dict(os.environ, {"RESEARCH_API_TOKEN": "secret-token"}):
            self.assertEqual(self.post({"summary": "x"}).status_code, 401)
            self.assertEqual(self.post({"summary": "x"}, token="wrong").status_code, 401)
            self.assertEqual(self.client.delete(
                "/api/research", headers={"Authorization": "Bearer nope"}).status_code, 401)
        self.assertFalse(os.path.exists(research.brief_path()))

    def test_valid_token_persists_and_get_reports(self):
        with patch.dict(os.environ, {"RESEARCH_API_TOKEN": "secret-token"}):
            resp = self.post({"generated_at": iso(datetime.now(timezone.utc)), "summary": "ok",
                              "symbol_bias": {"NVDA": {"bias": "bullish", "size_mult": 4}}},
                             token="secret-token")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_json()
            self.assertEqual(body["brief"]["symbol_bias"]["NVDA"]["size_mult"], 1.0)
            self.assertTrue(os.path.exists(research.brief_path()))
            bad = self.post({"symbol_bias": {"NVDA": {"bias": "up"}}}, token="secret-token")
            self.assertEqual(bad.status_code, 400)
            got = self.client.get("/api/research").get_json()
            self.assertTrue(got["active"])
            self.assertEqual(got["brief"]["summary"], "ok")
            state = self.client.get("/api/state").get_json()
            self.assertTrue(state["research"]["active"])
            self.assertEqual(state["research"]["summary"], "ok")
            self.assertEqual(self.client.delete(
                "/api/research", headers={"Authorization": "Bearer secret-token"}).status_code, 200)
        self.assertFalse(os.path.exists(research.brief_path()))
        self.assertFalse(self.client.get("/api/research").get_json()["active"])


if __name__ == "__main__":
    unittest.main()
