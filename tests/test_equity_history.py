import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app as dashboard
import config
import equity_history
import setup_pnl
import virtual_books
from equity_history import EquityHistory, downsample, history_path_for, iso, thin
from virtual_books import VirtualBooks

T0 = datetime(2026, 12, 13, 17, 0, 0, tzinfo=timezone.utc)


def at(seconds, base=T0):
    return base + timedelta(seconds=seconds)


def snap(hist, book, equity, now, force=False, **kw):
    return hist.snapshot(book, equity=equity, cash=kw.get("cash", equity), deployed=kw.get("deployed", 0.0),
                         day_pnl=kw.get("day_pnl", 0.0), total_pnl=kw.get("total_pnl", 0.0),
                         now=now, force=force)


def acct(equity=100_000.0, cash=None):
    return {"equity": equity, "cash": equity if cash is None else cash,
            "buying_power": equity * 2, "daytrading_buying_power": equity * 4,
            "non_marginable_buying_power": equity if cash is None else cash,
            "day_pnl": 0.0, "day_pnl_pct": 0.0, "multiplier": 2, "shorting_enabled": True}


def stock(symbol, qty, entry, price, side="long"):
    signed = -abs(qty) if side == "short" else abs(qty)
    value = price * abs(qty) * (-1 if side == "short" else 1)
    return {"symbol": symbol, "qty": signed, "side": side, "asset_class": "us_equity",
            "avg_entry": entry, "price": price, "market_value": value,
            "unrealized_pnl": (price - entry) * signed, "unrealized_pnl_pct": 0}


def coin(symbol, qty, entry, price):
    return {"symbol": symbol.replace("/", ""), "qty": qty, "side": "long", "asset_class": "crypto",
            "avg_entry": entry, "price": price, "market_value": qty * price,
            "unrealized_pnl": (price - entry) * qty, "unrealized_pnl_pct": 0}


def fill(fid, symbol, side, qty, price, when):
    return {"id": fid, "symbol": symbol, "side": side, "qty": qty, "price": price, "time": iso(when)}


class SnapshotThrottleTests(unittest.TestCase):
    def setUp(self):
        self.hist = EquityHistory(None)

    def test_first_point_is_recorded_and_has_every_field(self):
        self.assertTrue(snap(self.hist, "stocks", 50_000, T0, cash=49_000, deployed=1_000,
                             day_pnl=1.234, total_pnl=-2.5))
        point = self.hist.books["stocks"]["points"][0]
        self.assertEqual(point, {"ts": "2026-12-13T17:00:00Z", "equity": 50_000.0, "cash": 49_000.0,
                                 "deployed": 1_000.0, "day_pnl": 1.23, "total_pnl": -2.5})

    def test_books_are_kept_separately(self):
        snap(self.hist, "stocks", 50_000, T0)
        snap(self.hist, "crypto", 40_000, T0)
        self.assertEqual(len(self.hist.books["stocks"]["points"]), 1)
        self.assertEqual(self.hist.books["crypto"]["points"][0]["equity"], 40_000.0)

    def test_quiet_updates_inside_a_minute_are_skipped(self):
        snap(self.hist, "stocks", 50_000, T0)
        self.assertFalse(snap(self.hist, "stocks", 50_000.10, at(2)))     # too soon
        self.assertFalse(snap(self.hist, "stocks", 50_000.20, at(30)))    # small move, not a minute yet
        self.assertEqual(len(self.hist.books["stocks"]["points"]), 1)

    def test_a_fifty_cent_move_is_recorded_after_the_floor(self):
        snap(self.hist, "stocks", 50_000, T0)
        self.assertFalse(snap(self.hist, "stocks", 50_005, at(2)))        # big move but inside the 5s floor
        self.assertTrue(snap(self.hist, "stocks", 50_000.50, at(10)))
        self.assertEqual(len(self.hist.books["stocks"]["points"]), 2)

    def test_the_heartbeat_records_a_flat_book_every_minute(self):
        snap(self.hist, "stocks", 50_000, T0)
        self.assertTrue(snap(self.hist, "stocks", 50_000, at(60)))
        self.assertFalse(snap(self.hist, "stocks", 50_000, at(90)))
        self.assertTrue(snap(self.hist, "stocks", 50_000, at(120)))

    def test_force_always_writes_and_same_second_replaces(self):
        snap(self.hist, "stocks", 50_000, T0)
        self.assertTrue(snap(self.hist, "stocks", 50_001, at(1), force=True))
        self.assertTrue(snap(self.hist, "stocks", 50_002, at(1), force=True))
        points = self.hist.books["stocks"]["points"]
        self.assertEqual([p["equity"] for p in points], [50_000.0, 50_002.0])

    def test_clock_skew_never_moves_time_backwards(self):
        snap(self.hist, "stocks", 50_000, at(100))
        snap(self.hist, "stocks", 50_010, at(50), force=True)
        stamps = [p["ts"] for p in self.hist.books["stocks"]["points"]]
        self.assertEqual(stamps, sorted(stamps))


class PruneTests(unittest.TestCase):
    def points(self, count, step, end):
        return [{"ts": iso(end - timedelta(seconds=step * (count - 1 - i))), "equity": 1000.0 + i,
                 "cash": 0.0, "deployed": 0.0, "day_pnl": 0.0, "total_pnl": 0.0} for i in range(count)]

    def test_recent_points_stay_at_full_resolution(self):
        pts = self.points(600, 60, T0)          # ten hours, one per minute
        self.assertEqual(downsample(pts, T0), pts)

    def test_old_points_are_bucketed_and_the_anchor_survives(self):
        pts = self.points(20 * 24 * 60, 60, T0)  # twenty days at one per minute
        out = downsample(pts, T0)
        self.assertLess(len(out), len(pts) / 5)
        self.assertEqual(out[0], pts[0])
        self.assertEqual(out[-1], pts[-1])
        day_ago = T0 - timedelta(hours=24)
        recent = [p for p in out if equity_history._epoch(p["ts"]) >= day_ago.timestamp()]
        expected = [p for p in pts if equity_history._epoch(p["ts"]) >= day_ago.timestamp()]
        self.assertEqual(recent, expected)
        stamps = [p["ts"] for p in out]
        self.assertEqual(stamps, sorted(stamps))

    def test_hard_cap_is_enforced_without_losing_the_ends(self):
        pts = self.points(5000, 10, T0)         # about 14 hours: all "recent"
        out = downsample(pts, T0, max_points=800)
        self.assertLessEqual(len(out), 800)
        self.assertEqual(out[0], pts[0])
        self.assertEqual(out[-1], pts[-1])

    def test_snapshot_prunes_when_the_list_grows_past_the_limit(self):
        hist = EquityHistory(None)
        with patch.object(equity_history, "PRUNE_AT", 50), patch.object(equity_history, "MAX_POINTS", 30):
            for i in range(120):
                snap(hist, "stocks", 1000 + i, at(i * 10), force=True)
        self.assertLessEqual(len(hist.books["stocks"]["points"]), 55)
        self.assertEqual(hist.books["stocks"]["points"][0]["equity"], 1000.0)

    def test_markers_are_capped_oldest_first(self):
        hist = EquityHistory(None)
        with patch.object(equity_history, "MAX_MARKERS", 5):
            for i in range(9):
                hist.add_marker("stocks", marker_id="m%d" % i, symbol="AAPL", side="buy", qty=1,
                                price=10, fee=0, when=at(i))
        self.assertEqual([m["id"] for m in hist.books["stocks"]["markers"]], ["m4", "m5", "m6", "m7", "m8"])

    def test_thin_keeps_the_newest_points_whole(self):
        pts = self.points(5000, 60, T0)
        out = thin(pts, 400)
        self.assertEqual(len(out), 400)
        self.assertEqual(out[0], pts[0])
        self.assertEqual(out[-200:], pts[-200:])
        self.assertEqual(thin(pts[:10], 400), pts[:10])


class MarkerTests(unittest.TestCase):
    def setUp(self):
        self.hist = EquityHistory(None)

    def mark(self, book, symbol, side, qty, price, secs, fee=0.0, mid=None):
        return self.hist.add_marker(book, marker_id=mid or "%s-%s-%s" % (symbol, side, secs), symbol=symbol,
                                    side=side, qty=qty, price=price, fee=fee, when=at(secs),
                                    reason="why", setup="breakout")

    def test_long_round_trip_marks_entry_then_exit_with_realized_pnl(self):
        entry = self.mark("stocks", "AAPL", "buy", 10, 100, 0)
        exit_ = self.mark("stocks", "AAPL", "sell", 10, 103, 60)
        self.assertEqual((entry["kind"], entry["pnl"]), ("entry", None))
        self.assertEqual((exit_["kind"], exit_["pnl"]), ("exit", 30.0))
        for key in ("id", "ts", "book", "symbol", "side", "qty", "price", "pnl", "reason", "setup", "equity"):
            self.assertIn(key, exit_)
        self.assertEqual(exit_["setup"], "breakout")
        self.assertEqual(exit_["reason"], "why")

    def test_short_round_trip_and_partial_exits(self):
        self.mark("stocks", "TSLA", "sell_short", 10, 300, 0)
        half = self.mark("stocks", "TSLA", "buy", 4, 290, 10)
        rest = self.mark("stocks", "TSLA", "buy", 6, 310, 20)
        self.assertEqual(half["kind"], "exit")
        self.assertEqual(half["pnl"], 40.0)
        self.assertEqual(rest["pnl"], -60.0)
        self.assertEqual(self.hist.books["stocks"]["basis"], {})

    def test_adding_to_a_position_averages_the_cost(self):
        self.mark("crypto", "BTC/USD", "buy", 1, 100, 0)
        again = self.mark("crypto", "BTC/USD", "buy", 1, 120, 5)
        self.assertEqual(again["kind"], "entry")
        out = self.mark("crypto", "BTC/USD", "sell", 2, 130, 10)
        self.assertEqual(out["pnl"], 40.0)                      # (130 - 110) * 2

    def test_crypto_exit_pnl_is_net_of_the_fee(self):
        self.mark("crypto", "BTC/USD", "buy", 0.1, 50_000, 0)
        out = self.mark("crypto", "BTC/USD", "sell", 0.1, 49_000, 5, fee=12.25)
        self.assertEqual(out["pnl"], -112.25)

    def test_a_fill_that_flips_through_zero_opens_the_other_side(self):
        self.mark("stocks", "AAPL", "buy", 5, 100, 0)
        flip = self.mark("stocks", "AAPL", "sell_short", 8, 110, 5)
        self.assertEqual(flip["kind"], "exit")
        self.assertEqual(flip["pnl"], 50.0)
        self.assertEqual(self.hist.books["stocks"]["basis"]["AAPL"], {"qty": -3.0, "avg": 110.0})

    def test_selling_something_with_no_known_basis_is_an_exit_without_pnl(self):
        out = self.mark("stocks", "MSFT", "sell", 3, 400, 0)
        self.assertEqual((out["kind"], out["pnl"]), ("exit", None))

    def test_seeded_basis_prices_the_exit_of_a_pre_existing_position(self):
        self.hist.seed_basis("stocks", {"AAPL": (10.0, 100.0)})
        out = self.mark("stocks", "AAPL", "sell", 10, 108, 0)
        self.assertEqual(out["pnl"], 80.0)
        self.hist.seed_basis("stocks", {"MSFT": (1.0, 5.0)})         # second seed is ignored
        self.assertNotIn("MSFT", self.hist.books["stocks"]["basis"])

    def test_duplicate_marker_ids_are_ignored(self):
        self.mark("stocks", "AAPL", "buy", 1, 10, 0, mid="same")
        self.assertIsNone(self.mark("stocks", "AAPL", "buy", 1, 10, 1, mid="same"))
        self.assertEqual(len(self.hist.books["stocks"]["markers"]), 1)

    def test_pending_markers_resolve_to_current_equity_or_the_curve(self):
        snap(self.hist, "stocks", 1000, T0)
        snap(self.hist, "stocks", 1100, at(100), force=True)
        fresh = self.mark("stocks", "AAPL", "buy", 1, 10, 195)
        old = self.mark("stocks", "AAPL", "sell", 1, 11, 50)
        self.assertTrue(self.hist.has_pending("stocks"))
        self.hist.resolve_pending("stocks", 1234.5, at(200))
        self.assertFalse(self.hist.has_pending("stocks"))
        self.assertEqual(fresh["equity"], 1234.5)
        self.assertEqual(old["equity"], 1050.0)                  # halfway along the stored curve
        self.assertEqual(self.hist.chart("stocks")["marker_count"], 2)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_history_survives_a_reload(self):
        path = os.path.join(self.tmp.name, "hist.json")
        first = EquityHistory(path)
        snap(first, "stocks", 50_000, T0, force=True)
        snap(first, "crypto", 40_000, T0, force=True)
        first.add_marker("crypto", marker_id="f1", symbol="BTC/USD", side="buy", qty=0.1, price=50_000,
                         fee=0, when=at(5), reason="r", setup="s")
        first.resolve_pending("crypto", 40_000, at(6))
        again = EquityHistory(path)
        self.assertEqual(again.chart("stocks")["points"][0]["equity"], 50_000.0)
        self.assertEqual(again.chart("crypto")["markers"][0]["symbol"], "BTC/USD")
        self.assertEqual(again.books["crypto"]["basis"]["BTC/USD"]["qty"], 0.1)
        self.assertFalse(os.path.exists(path + ".tmp"))

    def test_routine_snapshots_are_flushed_on_demand(self):
        path = os.path.join(self.tmp.name, "hist.json")
        hist = EquityHistory(path)
        snap(hist, "stocks", 50_000, T0, force=True)
        snap(hist, "stocks", 50_100, at(61))                     # routine: may be buffered
        hist.flush()
        self.assertEqual(len(EquityHistory(path).books["stocks"]["points"]), 2)

    def test_a_corrupt_file_starts_empty_instead_of_crashing(self):
        path = os.path.join(self.tmp.name, "hist.json")
        with open(path, "w") as handle:
            handle.write("{not json")
        self.assertEqual(EquityHistory(path).chart("stocks")["points"], [])

    def test_history_file_sits_next_to_the_books_file(self):
        path = os.path.join(self.tmp.name, "data", "virtual_books.json")
        self.assertEqual(history_path_for(path, {}), os.path.join(self.tmp.name, "data", "virtual_books_history.json"))
        self.assertEqual(history_path_for(path, {"EQUITY_HISTORY_FILE": "/x/y.json"}), "/x/y.json")
        self.assertIsNone(history_path_for(None, {}))
        books = VirtualBooks(path, env={})
        books.initialize(acct(), [], now=T0)
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "data", "virtual_books_history.json")))

    def test_env_override_moves_the_history_file(self):
        target = os.path.join(self.tmp.name, "elsewhere", "curve.json")
        books = VirtualBooks(os.path.join(self.tmp.name, "books.json"), env={"EQUITY_HISTORY_FILE": target})
        books.initialize(acct(), [], now=T0)
        self.assertTrue(os.path.exists(target))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "virtual_books_history.json")))


class BooksHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "virtual_books.json")
        self.contexts = []

        def context(book, symbol, when):
            self.contexts.append((book, symbol))
            return "breakout", "unit test"

        self.context = context
        self.books = VirtualBooks(self.path, env={}, context=context)

    def test_initialize_records_the_starting_anchor_for_both_books(self):
        self.books.initialize(acct(100_000, cash=100_000 - 1_100 - 9_500),
                              [stock("AAPL", 10, 100, 110), coin("BTC/USD", 0.2, 48_000, 47_500)], now=T0)
        stocks = self.books.chart("stocks")
        crypto = self.books.chart("crypto")
        self.assertEqual(len(stocks["points"]), 1)
        self.assertEqual(stocks["points"][0], {"ts": "2026-12-13T17:00:00Z", "equity": 50_000.0,
                                               "cash": 48_900.0, "deployed": 1_100.0, "day_pnl": 0.0,
                                               "total_pnl": 0.0})
        self.assertEqual(crypto["points"][0]["equity"], 50_000.0)
        self.assertEqual(crypto["points"][0]["deployed"], 9_500.0)
        self.assertEqual(stocks["baseline"], 50_000.0)

    def test_views_are_throttled_and_follow_equity_moves(self):
        self.books.initialize(acct(), [], now=T0)
        for secs in (1, 2, 3):
            self.books.views([], acct(), now=at(secs))
        self.assertEqual(len(self.books.chart("stocks")["points"]), 1)
        held = [stock("AAPL", 100, 100, 101)]                       # +$100 on the stock book
        self.books.history.books["stocks"]["points"][0]["deployed"] = 0.0
        # cash was set at init as if flat, so a held position shows up as extra equity
        self.books.views(held, acct(), now=at(20))
        stocks = self.books.chart("stocks")["points"]
        self.assertEqual(len(stocks), 2)
        self.assertEqual(stocks[-1]["deployed"], 10_100.0)
        self.assertEqual(stocks[-1]["equity"], 60_100.0)
        self.assertEqual(len(self.books.chart("crypto")["points"]), 1)   # crypto did not move

    def test_a_fill_records_a_marker_on_its_own_book_and_forces_a_point(self):
        self.books.initialize(acct(), [], now=T0)
        self.books.apply_fill(fill("f1", "AAPL", "buy", 10, 100, at(60)))
        self.books.apply_fill(fill("f2", "BTC/USD", "buy", 0.1, 50_000, at(61)))
        self.books.views([stock("AAPL", 10, 100, 100), coin("BTC/USD", 0.1, 50_000, 50_000)],
                         acct(), now=at(62))
        stocks, crypto = self.books.chart("stocks"), self.books.chart("crypto")
        self.assertEqual([m["symbol"] for m in stocks["markers"]], ["AAPL"])
        self.assertEqual([m["symbol"] for m in crypto["markers"]], ["BTC/USD"])
        marker = stocks["markers"][0]
        self.assertEqual((marker["book"], marker["side"], marker["qty"], marker["price"]),
                         ("stocks", "buy", 10.0, 100.0))
        self.assertEqual((marker["kind"], marker["setup"], marker["reason"]), ("entry", "breakout", "unit test"))
        self.assertEqual(marker["equity"], 50_000.0)
        self.assertEqual(marker["ts"], "2026-12-13T17:01:00Z")
        self.assertEqual(len(stocks["points"]), 2)                    # the fill forced a point right away
        self.assertEqual(stocks["points"][-1]["ts"], "2026-12-13T17:01:02Z")
        self.assertEqual(stocks["points"][-1]["deployed"], 1_000.0)
        self.assertIn(("crypto", "BTC/USD"), self.contexts)

    def test_exit_marker_carries_realized_pnl_and_crypto_fee(self):
        self.books.initialize(acct(), [], now=T0)
        self.books.apply_fill(fill("1", "BTC/USD", "buy", 0.1, 50_000, at(10)))
        self.books.apply_fill(fill("2", "BTCUSD", "sell", 0.1, 49_000, at(20)))
        self.books.apply_fill(fill("3", "AAPL", "buy", 10, 100, at(11)))
        self.books.apply_fill(fill("4", "AAPL", "sell", 10, 103, at(21)))
        self.books.views([], acct(), now=at(25))
        exits = {m["symbol"]: m for b in ("stocks", "crypto") for m in self.books.chart(b)["markers"]
                 if m["kind"] == "exit"}
        fee = 4_900 * config.CRYPTO_TAKER_FEE_PCT / 100
        self.assertAlmostEqual(exits["BTC/USD"]["pnl"], round(-100 - fee, 2), places=2)
        self.assertEqual(exits["AAPL"]["pnl"], 30.0)

    def test_pre_existing_positions_price_their_exit_from_avg_entry(self):
        self.books.initialize(acct(100_000, cash=98_900), [stock("AAPL", 10, 100, 110)], now=T0)
        self.books.apply_fill(fill("1", "AAPL", "sell", 10, 112, at(30)))
        self.books.views([], acct(), now=at(31))
        self.assertEqual(self.books.chart("stocks")["markers"][0]["pnl"], 120.0)

    def test_duplicate_fills_do_not_duplicate_markers(self):
        self.books.initialize(acct(), [], now=T0)
        self.books.apply_fill(fill("1", "AAPL", "buy", 1, 100, at(10)))
        self.books.apply_fill(fill("1", "AAPL", "buy", 1, 100, at(10)))
        self.books.views([], acct(), now=at(11))
        self.assertEqual(len(self.books.chart("stocks")["markers"]), 1)

    def test_history_persists_across_a_restart(self):
        self.books.initialize(acct(), [], now=T0)
        self.books.apply_fill(fill("1", "AAPL", "buy", 10, 100, at(10)))
        self.books.views([stock("AAPL", 10, 100, 100)], acct(), now=at(12))
        again = VirtualBooks(self.path, env={}, context=self.context)
        chart = again.chart("stocks")
        self.assertEqual(len(chart["points"]), 2)
        self.assertEqual(chart["markers"][0]["symbol"], "AAPL")
        # more live movement appends to the same curve instead of starting over
        again.views([stock("AAPL", 10, 100, 120)], acct(), now=at(100))
        self.assertEqual(len(again.chart("stocks")["points"]), 3)
        self.assertEqual(again.chart("stocks")["points"][0]["ts"], "2026-12-13T17:00:00Z")

    def test_books_created_before_this_feature_get_a_first_sync_point(self):
        self.books.initialize(acct(), [], now=T0)
        os.remove(os.path.join(self.tmp.name, "virtual_books_history.json"))
        old = VirtualBooks(self.path, env={}, context=self.context)
        self.assertEqual(old.chart("stocks")["points"], [])
        old.views([], acct(), now=at(30))
        self.assertEqual(len(old.chart("stocks")["points"]), 1)
        self.assertEqual(len(old.chart("crypto")["points"]), 1)

    def test_a_failing_recorder_never_breaks_the_books(self):
        self.books.initialize(acct(), [], now=T0)
        with patch.object(self.books.history, "snapshot", side_effect=RuntimeError("disk full")), \
                patch.object(self.books.history, "add_marker", side_effect=RuntimeError("disk full")):
            self.assertTrue(self.books.apply_fill(fill("1", "AAPL", "buy", 10, 100, at(10))))
            views = self.books.views([stock("AAPL", 10, 100, 100)], acct(), now=at(20))
        self.assertAlmostEqual(views["stocks"]["cash"], 49_000)
        self.assertAlmostEqual(views["stocks"]["equity"], 50_000)

    def test_recording_does_not_change_book_accounting(self):
        with_history = VirtualBooks(None, env={})
        without = VirtualBooks(None, env={})
        without.history = equity_history.EquityHistory(None)
        for books in (with_history, without):
            books.initialize(acct(), [], now=T0)
            books.apply_fill(fill("1", "BTC/USD", "buy", 0.1, 50_000, at(10)))
            books.apply_fill(fill("2", "BTC/USD", "sell", 0.1, 51_000, at(20)))
        a = with_history.views([], acct(), now=at(30))
        b = without.views([], acct(), now=at(30))
        for name in ("stocks", "crypto"):
            for key in ("equity", "cash", "realized_pnl", "total_pnl", "day_pnl", "fees"):
                self.assertEqual(a[name][key], b[name][key])

    def test_default_context_reads_the_setup_ledger(self):
        saved = setup_pnl._LEDGER
        try:
            setup_pnl.configure_ledger(None)
            setup_pnl.note_open(symbol="BTC/USD", asset_class="crypto", side="long", qty=0.1,
                                entry=50_000, stop=49_000, target=52_000, setup="vwap", reason="vwap reclaim")
            self.assertEqual(virtual_books._ledger_context("crypto", "BTC/USD", at(5)),
                             ("vwap", "vwap reclaim"))
            now = datetime.now(timezone.utc)
            setup_pnl.note_close(symbol="BTC/USD", asset_class="crypto", qty=0.1, exit_price=49_000,
                                 reason="stop", side="long", closed_at=now)
            setup, reason = virtual_books._ledger_context("crypto", "BTC/USD", now + timedelta(seconds=5))
            self.assertEqual(setup, "vwap")
            self.assertEqual(reason, "stop")
            # A broker-side stop long after the ledger close gets no stale reason.
            self.assertEqual(virtual_books._ledger_context("crypto", "BTC/USD", now + timedelta(hours=3)),
                             (None, ""))
        finally:
            setup_pnl._LEDGER = saved


class StateEndpointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        virtual_books.configure_books(os.path.join(self.tmp.name, "books.json"), env={})
        virtual_books.get_books().context = lambda book, symbol, when: ("breakout", "unit test")
        self.client = dashboard.app.test_client()
        self.broker = dashboard.broker
        names = ("clock", "account", "positions", "filled_orders", "portfolio_history", "fill_activities")
        self.saved = {n: self.broker.__dict__.get(n) for n in names}
        self.password = dashboard.PASSWORD
        self.trader = dashboard.crypto_status.get("trader")
        dashboard.PASSWORD = ""
        dashboard.crypto_status["trader"] = None
        now = datetime.now(timezone.utc)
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

    def test_state_exposes_a_chart_for_each_book_and_keeps_old_fields(self):
        body = self.client.get("/api/state").get_json()
        for key in ("account", "positions", "crypto", "exposure", "setup_pnl", "limits", "equity_today"):
            self.assertIn(key, body)
        for name in ("stocks", "crypto"):
            book = body["books"][name]
            for field in ("starting_equity", "equity", "cash", "deployed", "realized_pnl", "total_pnl",
                          "day_pnl", "day_pnl_pct", "positions", "status"):
                self.assertIn(field, book)
            chart = book["chart"]
            self.assertEqual(set(chart["points"][0]), {"ts", "equity", "cash", "deployed", "day_pnl", "total_pnl"})
            self.assertEqual(chart["points"][0]["equity"], 40_000.0)
            self.assertEqual(chart["baseline"], 40_000.0)
            self.assertEqual(chart["markers"], [])
        self.assertIn("reconciliation", body["books"])

    def test_polling_does_not_bloat_the_curve_and_new_fills_show_up_as_markers(self):
        self.client.get("/api/state")
        self.client.get("/api/state")
        body = self.client.get("/api/state").get_json()
        self.assertEqual(len(body["books"]["crypto"]["chart"]["points"]), 1)
        later = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.fills = [fill("x1", "ETH/USD", "buy", 1, 2_000, later)]
        self.positions.append(coin("ETH/USD", 1, 2_000, 2_000))
        self.broker.account = lambda: acct(80_000, cash=80_000 - 9_500 - 1_100 - 2_000)
        virtual_books.get_books()._last_poll = 0.0
        with patch.object(virtual_books, "_FILL_POLL_SECONDS", 0.0):
            body = self.client.get("/api/state").get_json()
        chart = body["books"]["crypto"]["chart"]
        self.assertEqual([m["symbol"] for m in chart["markers"]], ["ETH/USD"])
        self.assertEqual(chart["markers"][0]["kind"], "entry")
        self.assertEqual(body["books"]["stocks"]["chart"]["markers"], [])
        self.assertEqual(chart["points"][-1]["deployed"], 9_500.0 + 2_000.0)   # the fill forced a fresh point
        self.assertEqual(json.loads(json.dumps(body))["books"]["crypto"]["chart"]["marker_count"], 1)

    def test_state_without_books_stays_backward_compatible(self):
        with patch.object(virtual_books, "books_for", return_value=None):
            body = self.client.get("/api/state").get_json()
        self.assertIsNone(body["books"])
        self.assertIn("account", body)


class DashboardPageTests(unittest.TestCase):
    def setUp(self):
        page = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page) as handle:
            self.html = handle.read()

    def test_stocks_equity_chart_renders_below_the_balance_card(self):
        for needle in ("STOCKS EQUITY", 'id="chartStocks"', "renderEquityCharts"):
            self.assertIn(needle, self.html)
        # Booker, Dec 18: crypto removed from the dashboard.
        for needle in ("CRYPTO EQUITY", 'id="chartCrypto"', 'id="bookCrypto"'):
            self.assertNotIn(needle, self.html)
        self.assertLess(self.html.index('id="bookStocks"'), self.html.index('id="chartStocks"'))
        self.assertLess(self.html.index('id="chartStocks"'), self.html.index('id="bookRecon"'))

    def test_timeframes_et_tooltips_and_no_external_chart_library(self):
        for needle in ('data-range="1H"', 'data-range="1D"', 'data-range="7D"', 'data-range="ALL"',
                       "America/New_York", "eqmark", "stroke-dasharray", "localStorage"):
            self.assertIn(needle, self.html)
        self.assertNotIn("cdn.jsdelivr", self.html)
        self.assertNotIn("<script src", self.html)

    def test_the_range_survives_polling_because_charts_are_not_rebuilt(self):
        # The chart cards are static markup; refresh() only calls renderEquityCharts, which keeps eqState.range.
        self.assertIn("eqState[name].chart =", self.html)
        self.assertNotIn("eqState[name].range =", self.html.split("function renderEquityCharts")[1].split("});")[0])


if __name__ == "__main__":
    unittest.main()
