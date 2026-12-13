[... earlier output omitted: 543 lines, 25660 characters dropped from the start ...]
        self.assertGreaterEqual(risk / full["entry"] * 100, 1.5 - 0.02)
        self.assertLessEqual(risk / full["entry"] * 100, 3.0 + 0.02)
        self.assertGreaterEqual(reward / risk, 2 - 1e-6)
        self.assertGreaterEqual(reward / full["entry"] * 100, 2.5 - 0.05)
        self.assertGreater(reward / full["entry"] * 100, 0.50)

    def test_near_miss_and_downtrend_do_not_signal(self):
        # Uptrend, then a tag of the range high from underneath. That used to be a half-size near.
        bars = trend_breakout(bar, volume=1000, last=100)
        prior_high = max(b["h"] for b in bars[:-1])
        last = bars[-1]
        last["c"] = prior_high * 0.999
        last["h"] = prior_high * 0.9995
        last["l"] = last["c"] * 0.998
        last["o"] = last["c"]
        now = last["t"]
        summary = summarize(bars, None, now=now)
        params = dict(LOOSE, allow_near=True, near_pct=0.3, min_rvol=0, require_trend=True)
        near = [s for s in signals_for("BTC/USD", bars, summary, params, now) if s["quality"] == "near"]
        self.assertEqual(near, [])
        self.assertNotIn("rolling_range", {s["setup"] for s in signals_for("BTC/USD", bars, summary, params, now)})

        down = []
        start = at(12, 0, 15)
        price = 100.0
        for i in range(48):
            close = price * (1 - 0.004)
            down.append(bar(start + timedelta(minutes=15 * i), price, price * 1.001, close * 0.999, close, 1000))
            price = close
        now = down[-1]["t"]
        summary = summarize(down, None, now=now)
        self.assertFalse(trend_allows(down, summary))
        self.assertEqual(signals_for("ETH/USD", down, summary, now=now), [])

    def test_breakdown_does_not_create_a_short(self):
        start = at(12, 4, 0)
        bars = [bar(start + timedelta(minutes=i), 10, 10.2, 9.8, 10) for i in range(4)]
        bars.append(bar(start + timedelta(minutes=4), 9.4, 9.5, 9.0, 9.2))
        now = start + timedelta(minutes=4)
        summary = summarize(bars, None, now=now)
        found = signals_for("ETH/USD", bars, summary, LOOSE, now)
        self.assertTrue(all(s["side"] == "long" for s in found))
        self.assertNotIn("short", {s["side"] for s in found})

    def test_below_vwap_is_not_a_long(self):
        bars = [bar(at(11, 2, i), 100, 100.5, 99.5, 100, 1000) for i in range(8)]
        bars.append(bar(at(11, 2, 8), 100, 100, 96, 96, 1000))
        bars.append(bar(at(11, 2, 9), 96, 98, 96, 97, 1000))
        now = at(11, 2, 9)
        summary = summarize(bars, None, now=now)
        self.assertLess(summary["last"], summary["vwap"])
        names = {s["setup"] for s in signals_for("DOGE/USD", bars, summary, LOOSE, now)}
        self.assertNotIn("mean_reversion", names)
        self.assertEqual(names, set())

    def test_saturday_bars_count_and_friday_does_not_set_vwap(self):
        friday = bar(at(11, 23, 0), 1, 1, 1, 1)
        saturday = bar(at(12, 3, 0), 2, 2, 2, 2)
        now = at(12, 3, 1)
        self.assertEqual(session_bars([friday, saturday], now), [saturday])
        summary = summarize([friday, saturday], None, now=now)
        self.assertEqual(summary["last"], 2)
        self.assertEqual(summary["vwap"], 2)

    def test_trail_waits_until_the_trade_clears_fees(self):
        plan = {"entry": 100, "stop": 98.5, "initial_stop": 98.5, "initial_risk": 1.5, "peak": 100}
        ratchet_stop(plan, 100.8)  # +0.8% is still inside fees and spread
        self.assertAlmostEqual(plan["stop"], 98.5)
        self.assertAlmostEqual(plan["peak"], 100.8)
        ratchet_stop(plan, 101.3)  # +1.3% arms the trail, one risk behind the peak
        self.assertAlmostEqual(plan["stop"], 99.8)
        self.assertLess(plan["stop"], 101.3)
        ratchet_stop(plan, 100.9)  # pullback does not loosen it
        self.assertAlmostEqual(plan["stop"], 99.8)
        self.assertAlmostEqual(plan["peak"], 101.3)

        wide = {"entry": 100, "stop": 90, "initial_stop": 90, "initial_risk": 10, "peak": 100}
        ratchet_stop(wide, 112)
        self.assertAlmostEqual(wide["stop"], 102)
        ratchet_stop(wide, 105)
        self.assertAlmostEqual(wide["stop"], 102)
        stop, limit = stop_limit_prices(wide["stop"], 0.01)
        self.assertLess(limit, stop)
        self.assertGreater(limit, 0)
        self.assertLess(stop - limit, stop * 0.01)

    def test_clock_deadlines_accept_a_string_without_comparing_time_to_str(self):
        now = datetime(2026, 12, 11, 20, 55, tzinfo=timezone.utc)  # 15:55 ET
        self.assertTrue(clock_reached(now, "15:55"))
        self.assertTrue(clock_reached(now, time(15, 55)))
        self.assertFalse(clock_reached(now, "15:56"))
        self.assertEqual(as_time("15:55"), time(15, 55))
        with self.assertRaises(TypeError):
            time(15, 55) < "15:55"


class LoopTests(unittest.TestCase):
    def setUp(self):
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
            patch("config.CRYPTO_CYCLE_MINUTES", 1),
            patch("agent.log"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def trader(self, rows=None, positions=None):
        broker = FakeCrypto(positions, rows)
        risk = CryptoRisk(state_path=None)
        return CryptoTrader(broker, risk=risk), broker

    def test_saturday_night_and_the_stock_close_still_trade(self):
        trader, broker = self.trader([
            signal("BTC/USD"),
            signal("ETH/USD", score=70, entry=50, stop=49, target=52.5),
        ])
        saturday = datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc)  # 03:00 ET
        delay = trader.step(saturday)
        self.assertEqual(delay, 60)
        markets = [e for e in broker.events if e[0] == "market"]
        self.assertEqual([e[1] for e in markets], ["BTC/USD", "ETH/USD"])
        self.assertNotIn("close_all", broker.events)
        self.assertNotIn("close_equities", broker.events)
        self.assertIn("BTC/USD", trader.risk.plans)
        self.assertLess(trader.risk.plans["BTC/USD"]["stop"], 100)

        broker.events.clear()
        close = datetime(2026, 12, 11, 20, 55, tzinfo=timezone.utc)  # 15:55 ET
        trader.risk.trades_today = 0
        trader.risk.plans.clear()
        trader.step(close)
        self.assertTrue(any(e[0] == "market" for e in broker.events))
        self.assertNotIn("close_all", broker.events)
        self.assertNotIn("close_equities", broker.events)

    def test_near_and_flat_book_do_not_force_a_buy(self):
        trader, broker = self.trader([signal("BTC/USD", factor=0.5, score=60)])
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append(kind)):
            trader.cycle(datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc))
        self.assertNotIn("crypto_fallback", logs)
        self.assertNotIn("crypto_trade", logs)
        self.assertFalse(any(e[0] == "market" for e in broker.events))
        self.assertEqual(trader.risk.trades_today, 0)

    def test_stop_and_target_close_the_position(self):
        held = [crypto_pos("BTC/USD", 0.2, 100)]
        held[0]["price"] = 90
        trader, broker = self.trader([], held)
        trader.risk.day = date(2026, 12, 12)
        trader.risk.plans["BTC/USD"] = {
            "entry": 100, "stop": 95, "initial_stop": 95, "initial_risk": 5,
            "target": 120, "peak": 100, "qty": 0.2, "resting_stop": None,
        }
        trader.cycle(datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc))
        self.assertIn(("close", "BTC/USD"), broker.events)
        self.assertNotIn("BTC/USD", trader.risk.plans)
        self.assertFalse(any(e[0] == "market" for e in broker.events))

        held = [crypto_pos("ETH/USD", 1, 100)]
        held[0]["price"] = 130
        trader, broker = self.trader([signal("ETH/USD", entry=130, stop=120, target=140)], held)
        # Quote comes from the snapshot row, which is the entry signal's bid.
        trader.broker.rows = [{"symbol": "ETH/USD", "bid": 130, "ask": 130.1, "signals": []}]
        trader.risk.day = date(2026, 12, 12)
        trader.risk.plans["ETH/USD"] = {
            "entry": 100, "stop": 90, "initial_stop": 90, "initial_risk": 10,
            "target": 120, "peak": 100, "qty": 1, "resting_stop": None,
        }
        trader.cycle(datetime(2026, 12, 12, 19, 0, tzinfo=timezone.utc))
        self.assertIn(("close", "ETH/USD"), broker.events)

    def test_daily_loss_flattens_crypto_and_does_not_open(self):
        held = [crypto_pos("BTC/USD", 0.2, 100, unrealized=-6000)]
        trader, broker = self.trader([signal()], held)
        trader.risk.day = date(2026, 12, 12)
        trader.risk.basis["BTC/USD"] = 0
        trader.cycle(datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc))
        self.assertIn(("close", "BTC/USD"), broker.events)
        self.assertTrue(trader.risk.halted_reason)
        self.assertFalse(any(e[0] == "market" for e in broker.events))

    def test_paused_engine_manages_stops_and_does_not_enter(self):
        trader, broker = self.trader([signal()], [crypto_pos("ETH/USD", 1, 50)])
        trader.pause()
        trader.cycle(datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc))
        self.assertFalse(any(e[0] == "market" for e in broker.events))
        self.assertEqual(trader.status()["status"], "paused")

    def test_disabled_run_does_not_sleep(self):
        trader, _broker = self.trader()
        with patch("config.CRYPTO_ENABLED", False):
            trader.run(sleep=lambda _s: (_ for _ in ()).throw(AssertionError("slept")))

    def test_paper_cycle_buys_when_alpaca_returns_bar_objects(self):
        bars = breakout_series(AlpacaBar)
        book = FakeCrypto()
        book.crypto_watchlist_snapshot = crypto_data_broker(bars).crypto_watchlist_snapshot

        def market_order(symbol, qty, side):
            book.events.append(("market", symbol, qty, side))
            book.positions_state.append(crypto_pos(symbol, qty, 10.71))
            return {"order_id": "1", "status": "filled", "filled_qty": qty}

        book.crypto_market_order = market_order
        trader = CryptoTrader(book, risk=CryptoRisk(state_path=None))
        when = bars[-1].timestamp
        trader.cycle(when)
        markets = [e for e in book.events if e[0] == "market"]
        self.assertEqual([e[1] for e in markets], ["BTC/USD"])
        self.assertEqual(markets[0][3], "buy")
        self.assertGreater(markets[0][2], 1000)
        plan = trader.risk.plans["BTC/USD"]
        risk = plan["entry"] - plan["stop"]
        reward = plan["target"] - plan["entry"]
        self.assertGreaterEqual(risk / plan["entry"] * 100, 1.49)
        self.assertGreaterEqual(reward / risk, 2 - 1e-6)
        self.assertGreater(trader.last["signals"], 0)
        self.assertIn("BTC/USD", trader.risk.plans)
        stops = [e for e in book.events if e[0] == "stop_limit"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(stops[0][1], "BTC/USD")
        self.assertLess(stops[0][4], stops[0][3])  # sell limit sits under the stop

    def test_open_count_resets_at_et_midnight_not_utc(self):
        trader, broker = self.trader([signal("BTC/USD")])
        # 18:30 ET on Dec 11. The UTC date is still Dec 11.
        trader.step(datetime(2026, 12, 11, 23, 30, tzinfo=timezone.utc))
        self.assertEqual(trader.risk.day, date(2026, 12, 11))
        self.assertEqual(trader.risk.trades_today, 1)
        self.assertIn("BTC/USD", trader.risk.plans)
        # 19:30 ET, already Dec 12 on the UTC clock. The counter must stay.
        broker.rows = []
        trader.step(datetime(2026, 12, 12, 0, 30, tzinfo=timezone.utc))
        self.assertEqual(trader.risk.day, date(2026, 12, 11))
        self.assertEqual(trader.risk.trades_today, 1)
        self.assertIn("BTC/USD", trader.risk.plans)
        trader.risk.trades_today = 40
        trader.risk.halted_reason = "Crypto daily loss limit hit (test)."
        trader.step(datetime(2026, 12, 12, 5, 5, tzinfo=timezone.utc))  # 00:05 ET
        self.assertEqual(trader.risk.day, date(2026, 12, 12))
        self.assertEqual(trader.risk.trades_today, 0)
        self.assertIsNone(trader.risk.halted_reason)
        self.assertIn("BTC/USD", trader.risk.plans)
        # July is EDT (UTC-4). 03:30 UTC is still the previous evening.
        trader.risk.day = date(2026, 7, 11)
        trader.risk.trades_today = 7
        trader.step(datetime(2026, 7, 12, 3, 30, tzinfo=timezone.utc))
        self.assertEqual(trader.risk.day, date(2026, 7, 11))
        self.assertEqual(trader.risk.trades_today, 7)
        trader.step(datetime(2026, 7, 12, 4, 30, tzinfo=timezone.utc))
        self.assertEqual(trader.risk.day, date(2026, 7, 12))
        self.assertEqual(trader.risk.trades_today, 0)

    def test_unlimited_cap_keeps_trading_and_a_set_cap_still_stops(self):
        when = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        trader, broker = self.trader([signal("BTC/USD")])
        trader.risk.day = date(2026, 12, 12)
        trader.risk.trades_today = 40
        with patch("config.CRYPTO_MAX_TRADES_PER_DAY", 0):
            trader.cycle(when)
        self.assertEqual([e[1] for e in broker.events if e[0] == "market"], ["BTC/USD"])
        self.assertEqual(trader.risk.trades_today, 41)

        trader, broker = self.trader([signal("ETH/USD", entry=50, stop=49, target=51.5)])
        trader.risk.day = date(2026, 12, 12)
        trader.risk.trades_today = 3
        logs = []
        with patch("config.CRYPTO_MAX_TRADES_PER_DAY", 3), \
                patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            trader.cycle(when)
        self.assertFalse(any(e[0] == "market" for e in broker.events))
        self.assertTrue(any(
            kind == "crypto_blocked" and "Max 3" in data.get("why", "") for kind, data in logs))

    def test_buy_sizes_down_to_available_usd(self):
        equity = 12528.01 / 0.25
        cash = 10967.11
        price = 10
        trader, broker = self.trader([
            signal("BTC/USD", entry=price, stop=price * 0.985, target=price * 1.0375),
        ])
        broker.account_state = account(equity=equity, cash=cash, buying_power=200_000)
        when = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        with patch("config.CRYPTO_CASH_BUFFER_PCT", 0.5):
            trader.cycle(when)
        markets = [e for e in broker.events if e[0] == "market"]
        self.assertEqual(len(markets), 1)
        notional = markets[0][2] * price
        self.assertLess(notional, cash)
        self.assertLess(notional, 12528.01)
        self.assertGreater(notional, 10_000)
        self.assertTrue(is_increment_multiple(markets[0][2], RULES["min_trade_increment"]))

    def test_later_buy_in_the_cycle_sees_cash_already_reserved(self):
        trader, broker = self.trader([
            signal("BTC/USD", score=90, entry=100, stop=98.5, target=103.75),
            signal("ETH/USD", score=80, entry=100, stop=98.5, target=103.75),
        ])
        broker.account_state = account(equity=100_000, cash=25_000, buying_power=200_000)
        broker.rules = dict(RULES, min_notional=500)
        when = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
        with patch("config.CRYPTO_CASH_BUFFER_PCT", 0.5):
            trader.cycle(when)
        markets = [e for e in broker.events if e[0] == "market"]
        self.assertEqual([e[1] for e in markets], ["BTC/USD"])
        self.assertGreater(markets[0][2] * 100, 20_000)
        self.assertLess(markets[0][2] * 100, 25_000)

    def test_insufficient_usd_from_the_broker_does_not_retry_the_cycle(self):
        trader, broker = self.trader([
            signal("BTC/USD", score=90),
            signal("ETH/USD", score=80, entry=50, stop=49, target=52.5),
        ])
        broker.account_state = account(cash=100_000, buying_power=200_000)

        def boom(symbol, qty, side):
            broker.events.append(("market", symbol, qty, side))
            raise RuntimeError(
                "insufficient balance for USD (requested: 12528.01, available: 10967.11)")

        broker.crypto_market_order = boom
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append(kind)):
            trader.cycle(datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc))
        self.assertEqual([e[1] for e in broker.events if e[0] == "market"], ["BTC/USD"])
        self.assertNotIn("crypto_error", logs)
        self.assertIn("crypto_blocked", logs)

    def test_account_log_carries_equity_and_pnl_without_a_line_every_cycle(self):
        held = [crypto_pos("BTC/USD", 0.2, 100, unrealized=12.5)]
        stock = {"symbol": "AAPL", "qty": 10, "side": "long", "asset_class": "us_equity",
                 "market_value": 1100, "unrealized_pnl": -4.25, "price": 110}
        trader, broker = self.trader([], held + [stock])
        broker.account_state = account(
            equity=100_000, cash=40_000, buying_power=80_000,
            day_pnl=-25.5, day_pnl_pct=-0.0255,
            non_marginable_buying_power=40_000,
        )
        logs = []

        def capture(kind, **data):
            logs.append((kind, data))

        start = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
        with patch("config.CRYPTO_ACCOUNT_LOG_MINUTES", 5), patch("agent.log", capture):
            trader.cycle(start)
            first = [data for kind, data in logs if kind == "crypto_account"]
            self.assertEqual(len(first), 1)
            snap = first[0]
            self.assertEqual(snap["equity"], 100_000)
            self.assertEqual(snap["cash"], 40_000)
            self.assertEqual(snap["buying_power"], 80_000)
            self.assertEqual(snap["day_pnl"], -25.5)
            self.assertEqual(snap["day_pnl_pct"], -0.0255)
            self.assertEqual(snap["crypto_day_pnl"], 0)  # baselined at the ET open
            self.assertEqual(snap["crypto_unrealized"], 12.5)
            self.assertEqual(snap["equity_unrealized"], -4.25)
            self.assertEqual(snap["non_marginable_buying_power"], 40_000)
            logs.clear()
            held[0]["unrealized_pnl"] = 30
            trader.cycle(start + timedelta(seconds=30))
            self.assertEqual([kind for kind, _data in logs if kind == "crypto_account"], [])
            broker.account_state["cash"] = 25_000
            trader.cycle(start + timedelta(minutes=2))
            moved = [data for kind, data in logs if kind == "crypto_account"]
            self.assertEqual(len(moved), 1)
            self.assertEqual(moved[0]["cash"], 25_000)
            self.assertEqual(moved[0]["crypto_unrealized"], 30)
            logs.clear()
            trader.cycle(start + timedelta(minutes=8))
            due = [kind for kind, _data in logs if kind == "crypto_account"]
            self.assertEqual(due, ["crypto_account"])


class BrokerCryptoTests(unittest.TestCase):
    def test_order_builders_follow_the_crypto_rules(self):
        order = build_crypto_order("btcusd", 0.015, "buy")
        self.assertEqual(order.symbol, "BTC/USD")
        self.assertEqual(order.qty, 0.015)
        self.assertEqual(order.side, OrderSide.BUY)
        self.assertEqual(order.time_in_force, TimeInForce.IOC)
        self.assertEqual(order.type, OrderType.MARKET)
        self.assertIsNone(order.order_class)
        self.assertIsNone(order.stop_loss)
        self.assertIsNone(order.take_profit)
        self.assertIsNone(order.position_intent)
        self.assertNotEqual(order.order_class, OrderClass.OTO)
        self.assertNotEqual(order.time_in_force, TimeInForce.DAY)

        stop = build_crypto_stop_limit("ETH/USD", 0.2, 100, 99.5)
        self.assertEqual(stop.side, OrderSide.SELL)
        self.assertEqual(stop.time_in_force, TimeInForce.GTC)
        self.assertEqual(stop.type, OrderType.STOP_LIMIT)
        self.assertEqual(stop.stop_price, 100)
        self.assertEqual(stop.limit_price, 99.5)
        self.assertIsNone(stop.order_class)

    def test_order_payload_qty_is_the_exact_decimal_string(self):
        edges = {
            "AVAX/USD": ("2200.4148205689", "2200.414820568"),
            "UNI/USD": ("4321.1234567894", "4321.123456789"),
            "DOT/USD": ("5678.9012345678", "5678.901234567"),
        }
        for symbol, (raw, expected) in edges.items():
            order = build_crypto_order(symbol, raw, "buy", increment="1e-9")
            fields = exact_qty_fields(order, format_qty(raw, "1e-9"))
            self.assertEqual(fields["qty"], expected)
            self.assertIsInstance(fields["qty"], str)
            self.assertEqual(json.dumps(fields["qty"]), f'"{expected}"')
            self.assertTrue(is_increment_multiple(fields["qty"], "1e-9"))
            self.assertTrue(_float_increment_rejects(expected, "1e-9"))

        stop = build_crypto_stop_limit("DOT/USD", "5678.9012345678", 4.5, 4.4, increment="1e-9")
        fields = exact_qty_fields(stop, format_qty("5678.9012345678", "1e-9"))
        self.assertEqual(fields["qty"], "5678.901234567")
        self.assertEqual(fields["side"].value, "sell")

    def test_snapshot_uses_crypto_bars_and_quotes(self):
        seen = {}

        class Data:
            def get_crypto_bars(self, req, feed=None):
                seen["bars"] = req
                class Bars:
                    data = {"BTC/USD": [bar(at(12, 3, 0), 1, 1.1, 0.9, 1)]}
                return Bars()

            def get_crypto_latest_quote(self, req, feed=None):
                seen["quotes"] = req
                return {"BTC/USD": type("Q", (), {"bid_price": 1.0, "ask_price": 1.01})()}

        class Trading:
            def get_asset(self, _symbol):
                raise RuntimeError("offline")

        broker = Broker.__new__(Broker)
        broker.crypto_data = Data()
        broker.trading = Trading()
        broker._crypto_assets = {}
        rows = broker.crypto_watchlist_snapshot(["btcusd"], now=at(12, 3, 1))
        self.assertEqual(seen["bars"].symbol_or_symbols, ["BTC/USD"])
        self.assertEqual(seen["bars"].timeframe.amount, 15)
        self.assertEqual(seen["bars"].timeframe.unit, TimeFrameUnit.Minute)
        self.assertEqual(seen["quotes"].symbol_or_symbols, ["BTC/USD"])
        self.assertEqual(rows[0]["symbol"], "BTC/USD")
        self.assertAlmostEqual(rows[0]["last"], 1.005)  # mid of the crypto quote, not the bar
        self.assertEqual(rows[0]["bid"], 1.0)

    def test_level_bar_reads_objects_dicts_and_keeps_fractional_volume(self):
        naive = datetime(2026, 12, 12, 8, 0)
        got = Broker._crypto_level_bar(AlpacaBar(naive, 1, 1.2, 0.8, 1.1, 0.4))
        self.assertEqual(got["v"], 0.4)
        self.assertEqual(got["c"], 1.1)
        self.assertEqual(got["t"], datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc))

        # Equity helper still counts whole shares. Crypto must not share it.
        shares = Broker._level_bar(AlpacaBar(at(12, 3, 0), 1, 1.2, 0.8, 1.1, 0.4))
        self.assertEqual(shares["v"], 0)

        level = Broker._crypto_level_bar(bar(at(12, 3, 0), 1, 1.2, 0.8, 1.1, 0.4))
        self.assertEqual(level["t"], at(12, 3, 0))
        self.assertEqual(level["v"], 0.4)

        raw = {"t": "2026-12-12T08:00:00Z", "o": "1", "h": "1.2", "l": "0.8", "c": "1.1", "v": "0.4"}
        got = Broker._crypto_level_bar(raw)
        self.assertEqual(got["v"], 0.4)
        self.assertEqual(got["t"], datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc))

        named = {
            "timestamp": at(12, 3, 0), "open": 1, "high": 1.2, "low": 0.8,
            "close": 1.1, "volume": 0.4,
        }
        got = Broker._crypto_level_bar(named)
        self.assertEqual(got["o"], 1.0)
        self.assertEqual(got["v"], 0.4)
        self.assertEqual(got["t"], at(12, 3, 0))

    def _scored_snapshot(self, bars):
        # Full setups need rel_volume. int(0.4) == 0 makes that None and blocks them.
        broker = crypto_data_broker(bars)
        last = bars[-1]
        when = last.timestamp if hasattr(last, "timestamp") else last["t"]
        return broker.crypto_watchlist_snapshot(["btcusd"], now=when)

    def _assert_fractional_breakout(self, rows):
        self.assertEqual(rows[0]["symbol"], "BTC/USD")
        self.assertEqual(rows[0]["rel_volume"], 1.0)
        self.assertIsNotNone(rows[0]["vwap"])
        momentum = [s for s in rows[0]["signals"] if s["setup"] == "momentum"]
        self.assertEqual(len(momentum), 1)
        self.assertEqual(momentum[0]["quality"], "full")
        self.assertEqual(momentum[0]["side"], "long")
        self.assertLess(momentum[0]["stop"], momentum[0]["entry"])

    def test_object_bars_score_a_full_setup(self):
        bars = breakout_series(AlpacaBar)
        bars.insert(0, None)  # a blank page slot must not abort the watchlist
        self._assert_fractional_breakout(self._scored_snapshot(bars))

    def test_dict_bars_score_a_full_setup(self):
        self._assert_fractional_breakout(self._scored_snapshot(breakout_series(bar)))

    def test_iso_and_naive_bars_stay_on_the_et_session(self):
        iso = [{"t": "2026-12-12T08:00:00Z", "o": 2, "h": 2.2, "l": 1.8, "c": 2, "v": 0.25}]
        naive = [AlpacaBar(datetime(2026, 12, 12, 8, 0), 2, 2.2, 1.8, 2, 0.25)]
        for bars in (iso, naive):
            rows = crypto_data_broker(bars, bid=2, ask=2.02).crypto_watchlist_snapshot(
                ["BTC/USD"], now=at(12, 3, 1))
            self.assertIsNotNone(rows[0]["vwap"])
            self.assertEqual(rows[0]["rel_volume"], 1.0)

    def test_close_cancels_before_retrying_a_locked_qty(self):
        class Trading:
            def __init__(self):
                self.calls = []
                self.locked = True

            def get_orders(self, _req):
                self.calls.append("list")
                return [type("O", (), {"symbol": "BTC/USD", "id": "abc"})()]

            def cancel_order_by_id(self, order_id):
                self.calls.append(("cancel", order_id))

            def close_position(self, symbol):
                self.calls.append(("close", symbol))
                if self.locked:
                    self.locked = False
                    raise RuntimeError(
                        '{"message": "insufficient qty available for order (held_for_orders)"}')

        trading = Trading()
        broker = Broker.__new__(Broker)
        broker.trading = trading
        self.assertTrue(qty_is_locked(RuntimeError("held_for_orders")))
        result = broker.close_crypto_position("BTCUSD")
        self.assertTrue(result["closed"])
        closes = [call for call in trading.calls if isinstance(call, tuple) and call[0] == "close"]
        self.assertEqual(closes[0], ("close", "BTC%2FUSD"))
        self.assertGreaterEqual(len(closes), 2)
        first_close = trading.calls.index(closes[0])
        self.assertTrue(any(call == ("cancel", "abc") for call in trading.calls[:first_close]))

    def test_missing_encoded_path_tries_the_slashless_symbol(self):
        class Trading:
            def __init__(self):
                self.closes = []

            def get_orders(self, _req):
                return []

            def cancel_order_by_id(self, _order_id):
                pass

            def close_position(self, symbol):
                self.closes.append(symbol)
                if symbol == "BTC%2FUSD":
                    raise RuntimeError('{"message": "position does not exist"}')
                if "/" in symbol:
                    raise RuntimeError('{"message": "position does not exist"}')

        trading = Trading()
        broker = Broker.__new__(Broker)
        broker.trading = trading
        result = broker.close_crypto_position("BTC/USD")
        self.assertTrue(result["closed"])
        self.assertIn("BTCUSD", trading.closes)
        self.assertLess(trading.closes.index("BTC%2FUSD"), trading.closes.index("BTCUSD"))

    def test_close_equities_leaves_crypto_open(self):
        broker = Broker.__new__(Broker)
        broker._positions = [
            {"symbol": "AAPL", "qty": 3, "side": "long", "asset_class": "us_equity"},
            {"symbol": "BTC/USD", "qty": 0.1, "side": "long", "asset_class": "crypto"},
        ]
        broker.positions = lambda: list(broker._positions)
        broker.closed = []

        def close_position(symbol):
            broker.closed.append(symbol)

        broker.close_position = close_position
        self.assertEqual(broker.close_equities(), ["AAPL"])
        self.assertEqual(broker.closed, ["AAPL"])

    def test_market_order_posts_a_quantized_qty_string(self):
        class Asset:
            tradable = True
            shortable = False
            fractionable = True
            min_order_size = "0.000000001"
            min_trade_increment = "0.000000001"
            price_increment = "0.0001"

            def __init__(self, symbol):
                self.symbol = symbol

        class Trading:
            def __init__(self):
                self.payloads = []

            def get_asset(self, symbol):
                return Asset(symbol)

            def submit_order(self, order_data):
                data = order_data.to_request_fields()
                self.payloads.append(data)
                return type("O", (), {
                    "id": "1", "status": "accepted", "filled_qty": data["qty"],
                })()

        trading = Trading()
        broker = Broker.__new__(Broker)
        broker.trading = trading
        broker._crypto_assets = {}
        cases = {
            "AVAX/USD": ("2200.4148205689", "2200.414820568"),
            "UNI/USD": ("4321.1234567894", "4321.123456789"),
            "DOT/USD": ("5678.9012345678", "5678.901234567"),
        }
        for symbol, (raw, expected) in cases.items():
            broker._crypto_assets.clear()
            result = broker.crypto_market_order(symbol, raw, "buy")
            payload = trading.payloads[-1]
            self.assertIsInstance(payload["qty"], str)
            self.assertEqual(payload["qty"], expected)
            self.assertEqual(json.dumps({"qty": payload["qty"]}), json.dumps({"qty": expected}))
            self.assertTrue(is_increment_multiple(payload["qty"], "1e-9"))
            self.assertEqual(result["filled_qty"], float(expected))
        broker.crypto_stop_limit("DOT/USD", "5678.9012345678", 4.5, 4.4)
        self.assertEqual(trading.payloads[-1]["qty"], "5678.901234567")

    def test_account_snapshot_includes_non_marginable_buying_power(self):
        class Account:
            equity = "100000"
            last_equity = "99000"
            cash = "10967.11"
            buying_power = "200000"
            non_marginable_buying_power = "10967.11"
            multiplier = "2"
            daytrading_buying_power = "0"
            shorting_enabled = False
            pattern_day_trader = False
            daytrade_count = 0
            trading_blocked = False
            account_blocked = False

        broker = Broker.__new__(Broker)

        class Trading:
            def get_account(self):
                return Account()

        broker.trading = Trading()
        snap = broker.account()
        self.assertEqual(snap["cash"], 10967.11)
        self.assertEqual(snap["buying_power"], 200_000)
        self.assertEqual(snap["non_marginable_buying_power"], 10967.11)
        self.assertEqual(snap["day_pnl"], 1000)
        self.assertIn("day_pnl_pct", snap)


class EquityFlattenTests(unittest.TestCase):
    def test_stock_close_does_not_flatten_crypto(self):
        class Book:
            def __init__(self):
                self.events = []
                self._positions = [
                    {"symbol": "SPY", "qty": 1, "side": "long", "asset_class": "us_equity"},
                    {"symbol": "BTC/USD", "qty": 0.2, "side": "long", "asset_class": "crypto"},
                ]

            def positions(self):
                return list(self._positions)

            def close_equities(self):
                self.events.append("close_equities")
                closed = [p["symbol"] for p in self._positions if p.get("asset_class") != "crypto"]
                self._positions = [p for p in self._positions if p.get("asset_class") == "crypto"]
                return closed

            def close_all(self):
                self.events.append("close_all")

        broker = Book()
        trader = Trader(broker=broker, client=object())
        trader.cycle = lambda clock: (_ for _ in ()).throw(AssertionError("equity cycle ran"))
        now = datetime(2026, 12, 11, 20, 55, tzinfo=timezone.utc)
        clock = {"is_open": True, "now": now.isoformat(), "next_close": (now + timedelta(minutes=5)).isoformat(),
                 "next_open": now.isoformat(), "_now_dt": now, "_next_close_dt": now + timedelta(minutes=5)}
        with patch("agent.log"):
            delay = trader.step(clock)
        self.assertEqual(delay, 60)
        self.assertEqual(broker.events, ["close_equities"])
        self.assertEqual(broker.positions()[0]["symbol"], "BTC/USD")


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.client = dashboard.app.test_client()
        self.broker = dashboard.broker
        self.saved = {
            "clock": self.broker.clock, "account": self.broker.account,
            "positions": self.broker.positions, "filled_orders": self.broker.filled_orders,
            "portfolio_history": self.broker.portfolio_history,
            "close_all": self.broker.close_all,
        }
        self.password = dashboard.PASSWORD
        self.trader = dashboard.crypto_status.get("trader")
        now = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
        self.broker.clock = lambda: {
            "is_open": False, "now": now.isoformat(), "next_open": now.isoformat(),
            "next_close": now.isoformat(),
        }
        self.broker.account = lambda: account(cash=50_000)
        self.broker.positions = lambda: [
            {"symbol": "AAPL", "qty": 10, "side": "long", "asset_class": "us_equity",
             "avg_entry": 100, "price": 110, "market_value": 1100, "unrealized_pnl": 100,
             "unrealized_pnl_pct": 10},
            crypto_pos("BTC/USD", 0.1, 100, unrealized=5),
        ]
        self.broker.filled_orders = lambda days=30: []
        self.broker.portfolio_history = lambda *args, **kwargs: []
        self.broker.close_all = lambda: setattr(self, "closed_all", True)
        self.closed_all = False
        risk = CryptoRisk(state_path=None)
        risk.day = date(2026, 12, 12)
        risk.trades_today = 2
        risk.plans["BTC/USD"] = {
            "stop": 90, "target": 130, "entry": 100, "initial_stop": 90,
            "initial_risk": 10, "peak": 110, "qty": 0.1, "setup": "momentum",
        }
        self.engine = CryptoTrader(FakeCrypto(), risk=risk)
        self.engine.day_pnl = 5
        self.engine.day_pnl_pct = 0.005
        dashboard.crypto_status["trader"] = self.engine
        dashboard.PASSWORD = ""

    def tearDown(self):
        for name, fn in self.saved.items():
            setattr(self.broker, name, fn)
        dashboard.crypto_status["trader"] = self.trader
        dashboard.PASSWORD = self.password

    def test_state_splits_books_and_keeps_basic_auth(self):
        dashboard.PASSWORD = "secret"
        blocked = self.client.get("/api/state")
        self.assertEqual(blocked.status_code, 401)
        self.assertIn("Basic", blocked.headers["WWW-Authenticate"])
        response = self.client.get("/api/state", auth=("anyone", "secret"))
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["crypto"]["status"], "running")
        self.assertEqual(body["crypto"]["session"], "24/7")
        self.assertEqual(body["crypto"]["open_positions"], 1)
        self.assertEqual(body["crypto"]["positions"][0]["stop"], 90)
        self.assertEqual(body["crypto"]["positions"][0]["target"], 130)
        self.assertEqual(body["crypto"]["trades_today"], 2)
        self.assertAlmostEqual(body["exposure"]["equity"], 1100)
        self.assertAlmostEqual(body["exposure"]["crypto"], 10)
        self.assertAlmostEqual(body["exposure"]["combined"], 1110)
        self.assertIn("equity_pct", body["exposure"])
        books = {p["symbol"]: p["asset_class"] for p in body["positions"]}
        self.assertEqual(books["AAPL"], "us_equity")
        self.assertEqual(books["BTC/USD"], "crypto")
        page_path = os.path.join(os.path.dirname(__file__), "..", "static", "index.html")
        with open(page_path) as page_file:
            page = page_file.read()
        self.assertIn("unlimited", page)
        self.assertIn("no daily open cap", page)

    def test_kill_switch_and_crypto_controls(self):
        dashboard.PASSWORD = ""
        paused = self.client.post("/api/flatten/crypto")
        self.assertEqual(paused.status_code, 200)
        self.assertTrue(self.engine.paused)
        self.client.post("/api/crypto/resume")
        self.assertFalse(self.engine.paused)
        self.client.post("/api/flatten")
        self.assertTrue(self.closed_all)
        self.assertTrue(self.engine.paused)
        self.assertEqual(self.engine.risk.plans, {})

    def test_payload_marks_crypto_off_when_disabled(self):
        with patch("config.CRYPTO_ENABLED", False):
            view, exposure = dashboard.crypto_payload([], None)
        self.assertFalse(view["enabled"])
        self.assertEqual(view["status"], "disabled")
        self.assertEqual(exposure["combined"], 0)

    def test_both_loops_start_on_their_own_threads(self):
        started = []
        with patch.object(dashboard, "run_agent", lambda: started.append("equities")), \
                patch.object(dashboard, "run_crypto", lambda: started.append("crypto")), \
                patch("config.CRYPTO_ENABLED", True):
            threads = dashboard.start_background()
            for thread in threads:
                thread.join(2)
        self.assertEqual(sorted(thread.name for thread in threads), ["crypto", "equities"])
        self.assertEqual(sorted(started), ["crypto", "equities"])

        started.clear()
        with patch.object(dashboard, "run_agent", lambda: started.append("equities")), \
                patch.object(dashboard, "run_crypto", lambda: started.append("crypto")), \
                patch("config.CRYPTO_ENABLED", False):
            threads = dashboard.start_background()
            for thread in threads:
                thread.join(2)
        self.assertEqual([thread.name for thread in threads], ["equities"])
        self.assertEqual(started, ["equities"])


class FeeAwareTests(unittest.TestCase):
    """The Dec 12 bleed: 0.15% stops, near-miss churn, and a halt that ignored fees."""

    def test_incident_stop_is_widened_past_round_trip_fees(self):
        price = 47685.31
        start = at(12, 6, 0)
        bars = [bar(start + timedelta(minutes=15 * i), price, price + 5, price - 5, price, 10)
                for i in range(30)]
        params = {
            "min_stop_pct": 1.5, "max_stop_pct": 3.0, "atr_mult": 1.5, "atr_period": 14,
            "min_reward_risk": 2.0, "target_r": 2.5, "min_target_pct": 2.5,
            "taker_fee_pct": 0.25, "spread_buffer_pct": 0.10,
        }
        stop, target = stop_and_target(price, price * 0.998, bars, params)
        risk = price - stop
        reward = target - price
        self.assertGreaterEqual(risk / price * 100, 1.5 - 0.02)
        self.assertLessEqual(risk / price * 100, 3.0 + 0.02)
        self.assertGreaterEqual(reward / risk, 2 - 1e-6)
        self.assertGreaterEqual(reward / price * 100, 2.5 - 0.05)
        self.assertGreater(reward / price * 100, 0.25 * 2 + 0.10)
        # The live order was stop 47613.78 (0.15%) and target 47792.60 (0.225%).
        self.assertGreater(risk, price - 47613.78)
        self.assertGreater(reward, 47792.60 - price)
        self.assertAlmostEqual(atr(bars, 14), 10, delta=1)

    def test_stop_caps_when_atr_is_wide_and_skips_a_far_level(self):
        price = 100.0
        start = at(12, 4, 0)
        wide = [bar(start + timedelta(minutes=15 * i), 100, 110, 90, 100, 5) for i in range(30)]
        params = {
            "min_stop_pct": 1.5, "max_stop_pct": 3.0, "atr_mult": 1.5, "atr_period": 14,
            "min_reward_risk": 2.0, "target_r": 2.5, "min_target_pct": 2.5,
            "taker_fee_pct": 0.25, "spread_buffer_pct": 0.10,
        }
        stop, target = stop_and_target(price, 99.5, wide, params)
        self.assertAlmostEqual((price - stop) / price * 100, 3.0, delta=0.05)
        self.assertGreaterEqual((target - price) / (price - stop), 2)
        self.assertEqual(stop_and_target(price, 95, wide, params), (None, None))

    def test_wide_spread_blocks_the_setup(self):
        bars = trend_breakout(bar, volume=1000, last=100)
        now = bars[-1]["t"]
        summary = summarize(bars, {"bid": 99, "ask": 101}, now=now)
        self.assertGreater((101 - 99) / 100 * 100, 0.20)
        self.assertEqual(signals_for("BTC/USD", bars, summary, now=now), [])


class ChurnAndHaltTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch("config.CRYPTO_WATCHLIST", ["BTC/USD", "ETH/USD"]),
            patch("config.CRYPTO_MAX_POSITION_PCT", 12),
            patch("config.CRYPTO_MAX_OPEN_POSITIONS", 3),
            patch("config.CRYPTO_MAX_GROSS_EXPOSURE_PCT", 40),
            patch("config.CRYPTO_MAX_TRADES_PER_DAY", 12),
            patch("config.CRYPTO_DAILY_LOSS_LIMIT_PCT", 3),
            patch("config.CRYPTO_ENTRIES_PER_CYCLE", 1),
            patch("config.CRYPTO_MIN_NOTIONAL", 1),
            patch("config.CRYPTO_COOLDOWN_MINUTES", 30),
            patch("config.CRYPTO_MIN_STOP_PCT", 1.5),
            patch("config.CRYPTO_MAX_STOP_PCT", 3.0),
            patch("config.CRYPTO_MIN_REWARD_RISK", 2.0),
            patch("config.CRYPTO_MIN_TARGET_PCT", 2.5),
            patch("agent.log"),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def trader(self, rows=None, positions=None):
        return CryptoTrader(FakeCrypto(positions, rows), risk=CryptoRisk(state_path=None))

    def test_incident_stop_is_rejected_by_the_order_gate(self):
        risk = CryptoRisk(state_path=None)
        reason = risk.check_order(
            "BTC/USD", 0.05, "buy", 47685.31, account(equity=89_792.44, cash=89_792.44),
            [], stop=47613.78, target=47792.60, rules=RULES)
        self.assertIn("minimum", reason.lower())

    def test_stop_out_cools_the_symbol_down(self):
        held = [crypto_pos("BTC/USD", 0.2, 100)]
        held[0]["price"] = 90
        trader = self.trader([], held)
        start = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        trader.risk.day = date(2026, 12, 12)
        trader.risk.plans["BTC/USD"] = {
            "entry": 100, "stop": 98.5, "initial_stop": 98.5, "initial_risk": 1.5,
            "target": 103.75, "peak": 100, "qty": 0.2, "resting_stop": None,
        }
        trader.cycle(start)
        self.assertNotIn("BTC/USD", trader.risk.plans)
        self.assertIn("BTC/USD", trader.risk.cooldowns)

        trader.broker.rows = [signal("BTC/USD")]
        logs = []
        with patch("agent.log", lambda kind, **data: logs.append((kind, data))):
            trader.cycle(start + timedelta(minutes=1))
        self.assertFalse(any(e[0] == "market" for e in trader.broker.events))
        self.assertTrue(any(kind == "crypto_blocked" and "cooling down" in data.get("why", "")
                            for kind, data in logs))

        trader.cycle(start + timedelta(minutes=31))
        self.assertTrue(any(e[0] == "market" and e[1] == "BTC/USD" for e in trader.broker.events))

    def test_equity_drop_halts_when_mark_pnl_undercounts_fees(self):
        trader = self.trader([])
        trader.broker.account_state = account(equity=89_792.44, cash=89_792.44)
        start = datetime(2026, 12, 12, 11, 46, tzinfo=timezone.utc)  # 06:46 ET
        trader.cycle(start)
        self.assertIsNone(trader.risk.halted_reason)
        self.assertAlmostEqual(trader.risk.equity_anchor, 89_792.44)
        # The live log's crypto_day_pnl. Real equity was already down ~12.8%.
        trader.risk.realized_today = -3971.72
        trader.broker.account_state = account(equity=78_329.68, cash=78_329.68)
        trader.broker.rows = [signal("BTC/USD")]
        trader.cycle(start + timedelta(hours=1))
        self.assertTrue(trader.risk.halted_reason)
        self.assertLess(trader.day_pnl, -10_000)
        self.assertAlmostEqual(trader.day_pnl, 78_329.68 - 89_792.44, delta=1)
        self.assertFalse(any(e[0] == "market" for e in trader.broker.events))

    def test_stock_pnl_is_not_charged_to_the_crypto_halt(self):
        stock = {"symbol": "AAPL", "qty": 10, "side": "long", "asset_class": "us_equity",
                 "market_value": 20_000, "unrealized_pnl": 0.0, "price": 100, "avg_entry": 100}
        trader = self.trader([], [stock])
        trader.broker.account_state = account(equity=100_000, cash=80_000)
        start = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)
        trader.cycle(start)
        stock["unrealized_pnl"] = -4000
        trader.broker.account_state = account(equity=96_000, cash=80_000)
        trader.broker.rows = [signal("BTC/USD")]
        trader.cycle(start + timedelta(minutes=5))
        self.assertIsNone(trader.risk.halted_reason)
        self.assertAlmostEqual(trader.day_pnl, 0, delta=1)
        self.assertTrue(any(e[0] == "market" for e in trader.broker.events))

        trader.broker.events.clear()
        trader.broker.account_state = account(equity=90_000, cash=74_000)
        trader.cycle(start + timedelta(minutes=6))
        self.assertTrue(trader.risk.halted_reason)
        self.assertLess(trader.day_pnl, -5_000)
        self.assertFalse(any(e[0] == "market" for e in trader.broker.events))


class PriceRoundTests(unittest.TestCase):
    def test_round_price_respects_the_increment(self):
        self.assertEqual(round_price(100.126, 0.01), 100.13)
        self.assertEqual(round_price(0.123456789), round(0.123456789, 6))


class CryptoRequireTrendEnv(unittest.TestCase):
    def test_require_trend_env_defaults_on_and_parses_false(self):
        self.assertIs(resolve_settings({})["crypto_require_trend"], True)
        for raw in ("false", "FALSE", "0", "no", "No", " off "):
            self.assertIs(resolve_settings({"CRYPTO_REQUIRE_TREND": raw})["crypto_require_trend"], False, raw)
        for raw in ("true", "TRUE", "1", "yes"):
            self.assertIs(resolve_settings({"CRYPTO_REQUIRE_TREND": raw})["crypto_require_trend"], True, raw)
        self.assertIs(resolve_settings({"CRYPTO_REQUIRE_TREND": ""})["crypto_require_trend"], True)

    def test_signal_params_follow_require_trend_setting(self):
        import config
        from unittest import mock
        with mock.patch.object(config, "CRYPTO_REQUIRE_TREND", False):
            self.assertIs(config.crypto_signal_params()["require_trend"], False)
        with mock.patch.object(config, "CRYPTO_REQUIRE_TREND", True):
            self.assertIs(config.crypto_signal_params()["require_trend"], True)


if __name__ == "__main__":
    unittest.main()
