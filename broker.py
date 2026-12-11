"""Thin wrapper around Alpaca: market data, account info, and orders.

Equity orders can carry a broker-side bracket stop. Crypto cannot: Alpaca's
SDK allows crypto order types market, limit, and stop_limit only, order class
simple only, and time-in-force gtc or ioc. Market crypto orders are IOC.
Protective stops are a GTC stop-limit plus a software check every crypto cycle.
"""
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest, GetPortfolioHistoryRequest, GetOrdersRequest,
    StopLimitOrderRequest, StopLossRequest, StopOrderRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus, OrderClass, PositionIntent
from alpaca.data.historical import StockHistoricalDataClient, CryptoHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import (
    CryptoBarsRequest, CryptoLatestQuoteRequest, NewsRequest,
    StockBarsRequest, StockLatestQuoteRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

import config
import crypto_market
import market

# Equity and crypto loops each hold a Broker, and both submit orders. The lock
# is process-wide so a kill switch can't race a crypto entry.
_MUTATION = threading.RLock()


def build_order_request(symbol, qty, side, stop=None, intent="open"):
    """Market order. Opening orders with a stop are OTO so the stop rests at the broker."""
    side_enum = OrderSide.BUY if side == "buy" else OrderSide.SELL
    if intent == "open":
        pos_intent = PositionIntent.BUY_TO_OPEN if side == "buy" else PositionIntent.SELL_TO_OPEN
    else:
        pos_intent = PositionIntent.BUY_TO_CLOSE if side == "buy" else PositionIntent.SELL_TO_CLOSE
    kwargs = dict(symbol=symbol, qty=qty, side=side_enum, time_in_force=TimeInForce.DAY,
                  position_intent=pos_intent)
    if stop is not None and intent == "open":
        kwargs["order_class"] = OrderClass.OTO
        kwargs["stop_loss"] = StopLossRequest(stop_price=round(float(stop), 2))
    return MarketOrderRequest(**kwargs)


def build_stop_request(symbol, qty, side, stop):
    """Standalone stop to re-arm protection after a partial exit. `side` is the exit side."""
    return StopOrderRequest(
        symbol=symbol, qty=qty,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        stop_price=round(float(stop), 2),
        position_intent=PositionIntent.BUY_TO_CLOSE if side == "buy" else PositionIntent.SELL_TO_CLOSE,
    )


def build_crypto_order(symbol, qty, side):
    """Crypto market order. IOC, simple class, no bracket and no position_intent.

    DAY, stop-market, trailing stops, and OTO/OCO/bracket are rejected for crypto.
    """
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    return MarketOrderRequest(
        symbol=config.normalize_crypto_symbol(symbol),
        qty=float(qty),
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.IOC,
    )


def build_crypto_stop_limit(symbol, qty, stop_price, limit_price):
    """GTC sell stop-limit. The only broker-side protective order crypto supports."""
    return StopLimitOrderRequest(
        symbol=config.normalize_crypto_symbol(symbol),
        qty=float(qty),
        side=OrderSide.SELL,
        time_in_force=TimeInForce.GTC,
        stop_price=float(stop_price),
        limit_price=float(limit_price),
    )


def _path_symbol(symbol):
    """URL-encode a crypto pair so /positions/BTC/USD is not read as two path segments."""
    return quote(config.normalize_crypto_symbol(symbol), safe="")


def qty_is_locked(exc):
    """True when Alpaca refused a close because an open order still holds the qty."""
    text = str(exc).lower()
    return "held_for_orders" in text or "held for order" in text or "insufficient qty" in text


def position_already_flat(exc):
    text = str(exc).lower()
    return ("does not exist" in text or "not found" in text
            or "no position" in text or "40410000" in text)


class Broker:
    def __init__(self):
        # The trading client refuses to construct without credentials. Placeholder
        # values let tests import the app; `app.py` still exits before serving if
        # the real keys are missing, and any live call with these values 401s.
        key = config.ALPACA_KEY or "missing"
        secret = config.ALPACA_SECRET or "missing"
        self.trading = TradingClient(key, secret, paper=not config.LIVE)
        self.data = StockHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)
        self.crypto_data = CryptoHistoricalDataClient(key, secret)
        self._assets = {}
        self._crypto_assets = {}

    # ---- clock & account ------------------------------------------------
    def clock(self):
        c = self.trading.get_clock()
        return {"is_open": c.is_open, "now": c.timestamp.isoformat(),
                "next_open": c.next_open.isoformat(), "next_close": c.next_close.isoformat(),
                "_next_close_dt": c.next_close, "_now_dt": c.timestamp}

    def account(self):
        a = self.trading.get_account()
        equity, last = float(a.equity), float(a.last_equity)
        multiplier = getattr(a, "multiplier", 1) or 1
        try:
            multiplier = float(multiplier)
        except (TypeError, ValueError):
            multiplier = 1.0
        return {"equity": equity, "cash": float(a.cash), "buying_power": float(a.buying_power),
                "start_of_day_equity": last, "day_pnl": equity - last,
                "day_pnl_pct": (equity - last) / last * 100 if last else 0.0,
                "shorting_enabled": bool(getattr(a, "shorting_enabled", False)),
                "multiplier": multiplier,
                "daytrading_buying_power": float(getattr(a, "daytrading_buying_power", 0) or 0),
                "pattern_day_trader": bool(getattr(a, "pattern_day_trader", False)),
                "daytrade_count": int(getattr(a, "daytrade_count", 0) or 0),
                "trading_blocked": bool(getattr(a, "trading_blocked", False)),
                "account_blocked": bool(getattr(a, "account_blocked", False))}

    def positions(self):
        """Open positions. `qty` is signed (negative for shorts) and `side` is long or short."""
        out = []
        for p in self.trading.get_all_positions():
            side = p.side.value if hasattr(p.side, "value") else str(p.side or "")
            side = str(side).lower()
            qty = float(p.qty)
            signed = -abs(qty) if side == "short" else abs(qty)
            asset_class = getattr(p, "asset_class", "") or ""
            asset_class = asset_class.value if hasattr(asset_class, "value") else str(asset_class)
            available = getattr(p, "qty_available", None)
            out.append({"symbol": p.symbol, "qty": signed,
                        "side": "short" if side == "short" else "long",
                        "asset_class": asset_class.lower(),
                        "avg_entry": float(p.avg_entry_price),
                        "price": float(p.current_price or 0),
                        "market_value": float(p.market_value or 0),
                        "unrealized_pnl": float(p.unrealized_pl or 0),
                        "unrealized_pnl_pct": float(p.unrealized_plpc or 0) * 100,
                        "qty_available": None if available is None else float(available)})
        return out

    def asset_info(self, symbol):
        """Cached Alpaca asset flags. Shortability rarely changes during a session."""
        symbol = symbol.upper()
        if symbol not in self._assets:
            a = self.trading.get_asset(symbol)
            self._assets[symbol] = {
                "symbol": symbol,
                "tradable": bool(a.tradable),
                "shortable": bool(a.shortable),
                "easy_to_borrow": bool(a.easy_to_borrow),
                "marginable": bool(a.marginable),
            }
        return self._assets[symbol]

    # ---- market data ----------------------------------------------------
    def quote(self, symbol):
        symbol = symbol.upper()
        return self.quotes([symbol]).get(symbol) or {"symbol": symbol, "bid": None, "ask": None}

    def quotes(self, symbols):
        """Latest bid/ask for many symbols in one request."""
        symbols = [s.upper() for s in symbols]
        if not symbols:
            return {}
        raw = self.data.get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=symbols, feed=DataFeed.IEX))
        out = {}
        for s in symbols:
            q = raw.get(s) if hasattr(raw, "get") else None
            if q is None:
                out[s] = {"symbol": s, "bid": None, "ask": None}
                continue
            bid = float(q.bid_price or 0) or None
            ask = float(q.ask_price or 0) or None
            out[s] = {"symbol": s, "bid": bid, "ask": ask}
        return out

    def _fetch_bars(self, symbols, minutes, days=6):
        symbols = [symbols.upper()] if isinstance(symbols, str) else [s.upper() for s in symbols]
        if not symbols:
            return {}
        start = datetime.now(timezone.utc) - timedelta(days=days)
        req = StockBarsRequest(symbol_or_symbols=symbols,
                               timeframe=TimeFrame(minutes, TimeFrameUnit.Minute),
                               start=start, feed=DataFeed.IEX)
        data = self.data.get_stock_bars(req).data or {}
        return {s: data.get(s, []) for s in symbols}

    def bars(self, symbol, minutes=5, count=60):
        rows = self._fetch_bars(symbol, minutes).get(symbol.upper(), [])[-count:]
        return [self._public_bar(b) for b in rows]

    @staticmethod
    def _public_bar(b):
        return {"t": b.timestamp.strftime("%m-%d %H:%M"), "o": round(float(b.open), 2),
                "h": round(float(b.high), 2), "l": round(float(b.low), 2),
                "c": round(float(b.close), 2), "v": int(b.volume)}

    @staticmethod
    def _level_bar(b):
        return {"t": b.timestamp, "o": float(b.open), "h": float(b.high),
                "l": float(b.low), "c": float(b.close), "v": int(b.volume)}

    def watchlist_snapshot(self, symbols, now=None):
        """VWAP, opening range, 1-minute setup scores, and quotes. Two data requests."""
        symbols = [s.upper() for s in symbols]
        # Two sessions of 1-minute bars covers the prior close (gap) and today's open.
        # Monday reaches back to Friday. One multi-symbol request, paginated by the client.
        raw = self._fetch_bars(symbols, minutes=1, days=4)
        qs = self.quotes(symbols)
        when = now or datetime.now(timezone.utc)
        rows = []
        for s in symbols:
            bars = [self._level_bar(b) for b in raw.get(s, [])]
            info = market.summarize(bars, qs.get(s), now=when,
                                    opening_range_minutes=config.OPENING_RANGE_MINUTES)
            info["symbol"] = s
            info["shortable"] = self._easy_to_short(s)
            info["signals"] = market.signals_for(
                s, bars, info, config.SIGNALS, now=when)
            rows.append(info)
        return rows

    def _easy_to_short(self, symbol):
        try:
            a = self.asset_info(symbol)
        except Exception:
            return None
        return bool(a["tradable"] and a["shortable"] and a["easy_to_borrow"] and a["marginable"])

    def headlines(self, symbols, limit=10):
        res = self.news.get_news(NewsRequest(symbols=",".join(symbols), limit=limit))
        items = res.data.get("news", []) if hasattr(res, "data") else []
        return [{"time": n.created_at.strftime("%m-%d %H:%M"), "symbols": n.symbols,
                 "headline": n.headline} for n in items]

    # ---- history (for the stats dashboard) ------------------------------
    def portfolio_history(self, period="1D", timeframe="5Min"):
        h = self.trading.get_portfolio_history(GetPortfolioHistoryRequest(
            period=period, timeframe=timeframe, intraday_reporting="market_hours"))
        return [{"t": t, "equity": e} for t, e in zip(h.timestamp, h.equity) if e]

    def filled_orders(self, days=30):
        orders = self.trading.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.CLOSED, limit=500, direction="asc",
            after=datetime.now(timezone.utc) - timedelta(days=days)))
        return [{"symbol": o.symbol, "side": o.side.value, "qty": float(o.filled_qty),
                 "price": float(o.filled_avg_price), "time": o.filled_at}
                for o in orders if o.filled_at and o.filled_avg_price and float(o.filled_qty) > 0]

    # ---- orders ---------------------------------------------------------
    def market_order(self, symbol, qty, side, stop=None, intent="open"):
        with _MUTATION:
            o = self.trading.submit_order(build_order_request(symbol, qty, side, stop=stop, intent=intent))
        return {"order_id": str(o.id), "status": str(o.status.value)}

    def stop_order(self, symbol, qty, side, stop):
        """Re-arm a stop after a partial exit cancelled the original one."""
        with _MUTATION:
            o = self.trading.submit_order(build_stop_request(symbol, qty, side, stop))
        return {"order_id": str(o.id), "status": str(o.status.value)}

    def cancel_open_orders(self, symbol):
        """Cancel resting orders on one symbol so an exit can't fill twice (stop + market)."""
        orders = self.trading.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.OPEN, symbols=[symbol], nested=False, limit=50))
        for o in orders or []:
            try:
                self.trading.cancel_order_by_id(o.id)
            except Exception:
                pass

    def close_position(self, symbol):
        """Flatten one symbol, long or short. Cancels a resting stop first."""
        with _MUTATION:
            self.cancel_open_orders(symbol)
            self.trading.close_position(symbol)

    def close_all(self):
        """Flatten every position, equities and crypto. Open orders are cancelled."""
        with _MUTATION:
            self.trading.close_all_positions(cancel_orders=True)

    def close_equities(self):
        """Flatten US equities and leave crypto positions open.

        The stock loop calls this at 15:50 ET and on a stock daily-loss halt.
        Crypto keeps trading through both.
        """
        closed = []
        for pos in self.positions():
            if config.is_crypto_position(pos):
                continue
            symbol = pos["symbol"]
            self.close_position(symbol)
            closed.append(symbol)
        return closed

    # ---- crypto ---------------------------------------------------------
    def crypto_asset_rules(self, symbol):
        """Cached min size, increment, and tradable flag. Lookup failure is not fatal."""
        symbol = config.normalize_crypto_symbol(symbol)
        if symbol in self._crypto_assets:
            return dict(self._crypto_assets[symbol])
        asset = None
        for candidate in (_path_symbol(symbol), symbol, symbol.replace("/", "")):
            try:
                asset = self.trading.get_asset(candidate)
                break
            except Exception:
                asset = None
        if asset is None:
            rules = {
                "symbol": symbol, "tradable": True, "shortable": False,
                "fractionable": True, "min_order_size": None,
                "min_trade_increment": None, "price_increment": None,
                "min_notional": config.CRYPTO_MIN_NOTIONAL, "unconfirmed": True,
            }
        else:
            def num(value):
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    return None
                return value if value > 0 else None

            rules = {
                "symbol": config.normalize_crypto_symbol(getattr(asset, "symbol", symbol) or symbol),
                "tradable": bool(getattr(asset, "tradable", True)),
                "shortable": bool(getattr(asset, "shortable", False)),
                "fractionable": bool(getattr(asset, "fractionable", True)),
                "min_order_size": num(getattr(asset, "min_order_size", None)),
                "min_trade_increment": num(getattr(asset, "min_trade_increment", None)),
                "price_increment": num(getattr(asset, "price_increment", None)),
                "min_notional": config.CRYPTO_MIN_NOTIONAL,
                "unconfirmed": False,
            }
        self._crypto_assets[symbol] = rules
        return dict(rules)

    def crypto_quotes(self, symbols):
        """Latest crypto bid/ask. One request, symbols in BTC/USD form."""
        symbols = [config.normalize_crypto_symbol(s) for s in symbols if config.is_crypto_symbol(s)]
        if not symbols:
            return {}
        raw = self.crypto_data.get_crypto_latest_quote(
            CryptoLatestQuoteRequest(symbol_or_symbols=symbols))
        out = {}
        for s in symbols:
            q = raw.get(s) if hasattr(raw, "get") else None
            if q is None:
                out[s] = {"symbol": s, "bid": None, "ask": None}
                continue
            bid = float(q.bid_price or 0) or None
            ask = float(q.ask_price or 0) or None
            out[s] = {"symbol": s, "bid": bid, "ask": ask}
        return out

    def _fetch_crypto_bars(self, symbols, minutes=1, hours=36):
        symbols = [config.normalize_crypto_symbol(s) for s in symbols if config.is_crypto_symbol(s)]
        if not symbols:
            return {}
        start = datetime.now(timezone.utc) - timedelta(hours=hours)
        req = CryptoBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame(minutes, TimeFrameUnit.Minute),
            start=start)
        data = self.crypto_data.get_crypto_bars(req).data or {}
        return {s: data.get(s, []) for s in symbols}

    def crypto_watchlist_snapshot(self, symbols, now=None):
        """1-minute bars plus latest quotes, scored with the long-only crypto setups."""
        symbols = [config.normalize_crypto_symbol(s) for s in symbols if config.is_crypto_symbol(s)]
        raw = self._fetch_crypto_bars(symbols, minutes=1, hours=36)
        quotes = self.crypto_quotes(symbols)
        when = now or datetime.now(timezone.utc)
        rows = []
        for s in symbols:
            rules = self.crypto_asset_rules(s)
            bars = [market._level_bar(b) if not isinstance(b, dict) else b for b in raw.get(s, [])]
            info = crypto_market.summarize(bars, quotes.get(s), now=when)
            info["symbol"] = s
            info["signals"] = [] if rules.get("tradable") is False else crypto_market.signals_for(
                s, bars, info, config.SIGNALS, now=when, increment=rules.get("price_increment"))
            rows.append(info)
        return rows

    def crypto_market_order(self, symbol, qty, side):
        with _MUTATION:
            order = self.trading.submit_order(build_crypto_order(symbol, qty, side))
        status = order.status.value if hasattr(order.status, "value") else order.status
        return {"order_id": str(order.id), "status": str(status),
                "filled_qty": float(getattr(order, "filled_qty", 0) or 0)}

    def crypto_stop_limit(self, symbol, qty, stop_price, limit_price):
        with _MUTATION:
            order = self.trading.submit_order(
                build_crypto_stop_limit(symbol, qty, stop_price, limit_price))
        status = order.status.value if hasattr(order.status, "value") else order.status
        return {"order_id": str(order.id), "status": str(status)}

    def cancel_crypto_orders(self, symbol):
        """Cancel every open order on a crypto pair, slash or slashless.

        A resting stop-limit holds qty. Closing before this cancel is the
        held_for_orders failure.
        """
        target = config.normalize_crypto_symbol(symbol)
        aliases = {target, target.replace("/", "")}
        try:
            orders = self.trading.get_orders(GetOrdersRequest(
                status=QueryOrderStatus.OPEN, nested=True, limit=200))
        except Exception:
            orders = []
        for order in orders or []:
            raw = str(getattr(order, "symbol", "") or "")
            if config.normalize_crypto_symbol(raw) != target and raw.upper() not in aliases:
                continue
            try:
                self.trading.cancel_order_by_id(order.id)
            except Exception:
                pass
        # The symbols filter is a second pass in case the unfiltered list was capped.
        for alias in (target, target.replace("/", "")):
            try:
                self.cancel_open_orders(alias)
            except Exception:
                pass

    def close_crypto_position(self, symbol):
        """Cancel resting crypto orders, then close. Retry once if qty is still locked.

        The path symbol is URL-encoded (BTC%2FUSD). A slash in the raw path is
        parsed as two segments and the close never reaches the position.
        """
        symbol = config.normalize_crypto_symbol(symbol)
        candidates = []
        for candidate in (_path_symbol(symbol), symbol, symbol.replace("/", "")):
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        last_error = None
        flat_misses = 0
        with _MUTATION:
            self.cancel_crypto_orders(symbol)
            for candidate in candidates:
                try:
                    self.trading.close_position(candidate)
                    return {"closed": True, "symbol": symbol}
                except Exception as exc:
                    if qty_is_locked(exc):
                        self.cancel_crypto_orders(symbol)
                        try:
                            self.trading.close_position(candidate)
                            return {"closed": True, "symbol": symbol, "retried": True}
                        except Exception as again:
                            exc = again
                    # A 404 on BTC%2FUSD can mean the path was wrong, not that the
                    # position is gone. Try the slashless alias before giving up.
                    if position_already_flat(exc):
                        flat_misses += 1
                        continue
                    last_error = exc
        if flat_misses and last_error is None:
            return {"closed": True, "symbol": symbol, "already_flat": True}
        if last_error:
            raise last_error
        return {"closed": False, "symbol": symbol}
