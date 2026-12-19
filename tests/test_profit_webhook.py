"""Signed profit-taken webhook: fires only for new stock Profit Vault sweeps."""
import hashlib
import hmac
import json
import os
import re
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

import notifier
import virtual_books
from test_virtual_books import FakeBroker, T0, T1, acct, fill
from virtual_books import VirtualBooks

ENV = {"PROFIT_WEBHOOK_URL": "https://example.invalid/hook", "PROFIT_WEBHOOK_SECRET": "test-secret"}


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, book, sweep, stocks_total=None, **kw):
        self.calls.append((book, dict(sweep), stocks_total))


def fresh(path=None):
    books = VirtualBooks(path, env={})
    books.initialize(acct(100_000), [], now=T0)
    return books


class SignatureTests(unittest.TestCase):
    def test_header_format_and_hmac_over_timestamp_dot_body(self):
        seen = {}

        class Resp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout=None):
            seen["req"] = req
            seen["timeout"] = timeout
            return Resp()

        body = b'{"event":"profit_taken"}'
        before = int(time.time())
        self.assertTrue(notifier.send(body, ENV["PROFIT_WEBHOOK_URL"], "test-secret", opener=opener))
        req = seen["req"]
        header = req.get_header(notifier.SIGNATURE_HEADER.capitalize())
        m = re.fullmatch(r"t=(\d+),v1=([0-9a-f]{64})", header)
        self.assertIsNotNone(m, header)
        t = int(m.group(1))
        self.assertGreaterEqual(t, before)
        expected = hmac.new(b"test-secret", f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        self.assertEqual(m.group(2), expected)
        self.assertEqual(req.data, body)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(seen["timeout"], 5)

    def test_network_error_is_caught(self):
        def boom(req, timeout=None):
            raise urllib.error.URLError("down")
        self.assertFalse(notifier.send(b"{}", "https://example.invalid", "s", opener=boom))

        def bad(req, timeout=None):
            raise ValueError("bad url")
        self.assertFalse(notifier.send(b"{}", "nonsense", "s", opener=bad))


class PayloadTests(unittest.TestCase):
    def test_payload_fields(self):
        sweep = {"ts": "2026-12-18T15:00:00+00:00", "book": "stocks", "amount": 84.2,
                 "symbol": "TSLA", "fill_id": "f9", "trade_pnl": 90.1, "vault_after": 1361.75}
        p = notifier.build_payload(sweep, 99682.838)
        self.assertEqual(p, {"event": "profit_taken", "book": "stocks", "symbol": "TSLA",
                             "trade_pnl": 90.1, "amount": 84.2, "vault_after": 1361.75,
                             "stocks_total": 99682.84, "fill_id": "f9",
                             "ts": "2026-12-18T15:00:00+00:00"})

    def test_sends_compact_signed_body_on_daemon_thread(self):
        sent = []
        sweep = {"ts": "t", "amount": 10.0, "symbol": "SPY", "fill_id": "x",
                 "trade_pnl": 12.0, "vault_after": 10.0}
        with patch.object(notifier, "send", lambda body, url, secret: sent.append((body, url, secret))):
            th = notifier.notify_profit_sweep("stocks", sweep, 50_010.0, env=ENV)
            self.assertIsNotNone(th)
            self.assertTrue(th.daemon)
            th.join(5)
        body, url, secret = sent[0]
        self.assertEqual(url, ENV["PROFIT_WEBHOOK_URL"])
        self.assertNotIn(b" ", body)
        self.assertEqual(json.loads(body)["symbol"], "SPY")


class NoOpTests(unittest.TestCase):
    def check_none(self, book, sweep, env):
        with patch.object(notifier, "send") as s:
            self.assertIsNone(notifier.notify_profit_sweep(book, sweep, env=env))
            s.assert_not_called()

    def test_unset_url_or_secret(self):
        sweep = {"amount": 5.0}
        self.check_none("stocks", sweep, {})
        self.check_none("stocks", sweep, {"PROFIT_WEBHOOK_URL": ENV["PROFIT_WEBHOOK_URL"]})
        self.check_none("stocks", sweep, {"PROFIT_WEBHOOK_SECRET": "x"})
        self.check_none("stocks", sweep, {**ENV, "PROFIT_WEBHOOK_SECRET": "  "})

    def test_non_positive_amount_or_other_book(self):
        self.check_none("stocks", {"amount": 0}, ENV)
        self.check_none("stocks", {"amount": -3}, ENV)
        self.check_none("stocks", {}, ENV)
        self.check_none("crypto", {"amount": 5.0}, ENV)


class BooksHookTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder()
        self.p1 = patch.object(notifier, "notify_profit_sweep", self.rec)
        self.p2 = patch.object(notifier, "enabled", lambda env=None: True)
        self.p1.start(); self.p2.start()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.p1.stop(); self.p2.stop()
        self.tmp.cleanup()

    def test_stock_profit_sweep_notifies_once_with_fields(self):
        b = fresh()
        b.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        self.assertEqual(self.rec.calls, [])
        b.apply_fill(fill("2", "AAPL", "sell", 100, 105))
        self.assertEqual(len(self.rec.calls), 1)
        book, row, total = self.rec.calls[0]
        self.assertEqual(book, "stocks")
        self.assertEqual(row["symbol"], "AAPL")
        self.assertEqual(row["fill_id"], "2")
        self.assertAlmostEqual(row["amount"], 500)
        self.assertAlmostEqual(row["trade_pnl"], 500)
        self.assertAlmostEqual(row["vault_after"], 500)
        self.assertAlmostEqual(total, 50_500)
        # duplicate fill id is ignored, so no second alert
        b.apply_fill(fill("2", "AAPL", "sell", 100, 105))
        self.assertEqual(len(self.rec.calls), 1)

    def test_stocks_total_marks_remaining_open_positions(self):
        b = fresh()
        b.apply_fill(fill("1", "MSFT", "buy", 10, 200))
        b.apply_fill(fill("2", "AAPL", "buy", 100, 100))
        b.apply_fill(fill("4", "AAPL", "sell", 100, 105))
        _, _, total = self.rec.calls[-1]
        # MSFT still held, valued at its last fill price 200.
        self.assertAlmostEqual(total, 50_500)

    def test_loss_and_crypto_do_not_notify(self):
        b = fresh()
        b.apply_fill(fill("1", "AAPL", "buy", 10, 100))
        b.apply_fill(fill("2", "AAPL", "sell", 10, 90))
        b.apply_fill(fill("3", "BTC/USD", "buy", 0.1, 50_000))
        b.apply_fill(fill("4", "BTC/USD", "sell", 0.1, 60_000))
        self.assertEqual(self.rec.calls, [])

    def test_load_restart_and_migration_do_not_notify(self):
        path = os.path.join(self.tmp.name, "books.json")
        broker = FakeBroker(acct(100_000), fills=[fill("1", "AAPL", "buy", 100, 100),
                                                  fill("2", "AAPL", "sell", 50, 110)])
        first = VirtualBooks(path, env={})
        first.refresh(broker, now=T0)
        first.sync_fills(broker, force=True)
        self.assertEqual(len(self.rec.calls), 1)   # the live sweep
        again = VirtualBooks(path, env={})          # restart: load from disk
        again.refresh(broker, now=T1)
        again.sync_fills(broker, force=True)       # same fills re-read, deduped
        self.assertEqual(len(self.rec.calls), 1)
        with open(path) as h:
            legacy = json.load(h)
        legacy["version"] = 1
        for bk in legacy["books"].values():
            bk.pop("basis", None)
        with open(path, "w") as h:
            json.dump(legacy, h)
        VirtualBooks(path, env={}).load()
        self.assertEqual(len(self.rec.calls), 1)


class FailureIsolationTests(unittest.TestCase):
    def test_webhook_failure_never_breaks_fill_path(self):
        b = fresh()
        b.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        with patch.dict(os.environ, ENV), \
             patch.object(notifier.urllib.request, "urlopen", side_effect=OSError("offline")):
            self.assertTrue(b.apply_fill(fill("2", "AAPL", "sell", 100, 105)))
            time.sleep(0.2)
        self.assertAlmostEqual(b.views([], None, now=T1)["stocks"]["vault_balance"], 500)

        with patch.dict(os.environ, ENV), \
             patch.object(notifier, "notify_profit_sweep", side_effect=RuntimeError("x")):
            b.apply_fill(fill("3", "AAPL", "buy", 100, 100))
            self.assertTrue(b.apply_fill(fill("4", "AAPL", "sell", 100, 105)))
        self.assertAlmostEqual(b.views([], None, now=T1)["stocks"]["vault_balance"], 1000)

    def test_real_thread_send_posts_signed_request(self):
        captured = []

        class Resp:
            status = 202
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_open(req, timeout=None):
            captured.append(req)
            return Resp()

        b = fresh()
        b.apply_fill(fill("1", "AAPL", "buy", 100, 100))
        with patch.dict(os.environ, ENV), patch.object(notifier.urllib.request, "urlopen", fake_open):
            b.apply_fill(fill("2", "AAPL", "sell", 100, 105))
            for _ in range(50):
                if captured:
                    break
                time.sleep(0.05)
        self.assertEqual(len(captured), 1)
        p = json.loads(captured[0].data)
        self.assertEqual(p["event"], "profit_taken")
        self.assertEqual(p["book"], "stocks")
        self.assertAlmostEqual(p["stocks_total"], 50_500)


if __name__ == "__main__":
    unittest.main()
