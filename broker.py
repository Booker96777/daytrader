"""Thin wrapper around Alpaca: market data, account info, and orders."""
from datetime import datetime, timedelta, timezone

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest, GetPortfolioHistoryRequest, GetOrdersRequest,
    StopLossRequest, StopOrderRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus, OrderClass, PositionIntent
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest, NewsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

import config
import market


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


class Broker:
    def __init__(self):
        self.trading = TradingClient(config.ALPACA_KEY, config.ALPACA_SECRET, paper=not config.LIVE)
        self.data = StockHistoricalDataClient(config.ALPACA_KEY, config.ALPACA_SECRET)
        self.news = NewsClient(config.ALPACA_KEY, config.ALPACA_SECRET)
        self._assets = {}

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
            out.append({"symbol": p.symbol, "qty": signed,
                        "side": "short" if side == "short" else "long",
                        "avg_entry": float(p.avg_entry_price),
                        "price": float(p.current_price or 0),
                        "market_value": float(p.market_value or 0),
                        "unrealized_pnl": float(p.unrealized_pl or 0),
                        "unrealized_pnl_pct": float(p.unrealized_plpc or 0) * 100})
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
        o = self.trading.submit_order(build_order_request(symbol, qty, side, stop=stop, intent=intent))
        return {"order_id": str(o.id), "status": str(o.status.value)}

    def stop_order(self, symbol, qty, side, stop):
        """Re-arm a stop after a partial exit cancelled the original one."""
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
        self.cancel_open_orders(symbol)
        self.trading.close_position(symbol)

    def close_all(self):
        """Flatten every position. Alpaca covers shorts and sells longs; open orders are cancelled."""
        self.trading.close_all_positions(cancel_orders=True)
