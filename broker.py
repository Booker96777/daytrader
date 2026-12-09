"""Thin wrapper around Alpaca: market data, account info, and orders."""
from datetime import datetime, timedelta, timezone

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest, GetPortfolioHistoryRequest, GetOrdersRequest
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import StockBarsRequest, StockLatestQuoteRequest, NewsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

import config


class Broker:
    def __init__(self):
        self.trading = TradingClient(config.ALPACA_KEY, config.ALPACA_SECRET, paper=not config.LIVE)
        self.data = StockHistoricalDataClient(config.ALPACA_KEY, config.ALPACA_SECRET)
        self.news = NewsClient(config.ALPACA_KEY, config.ALPACA_SECRET)

    # ---- clock & account ------------------------------------------------
    def clock(self):
        c = self.trading.get_clock()
        return {"is_open": c.is_open, "now": c.timestamp.isoformat(),
                "next_open": c.next_open.isoformat(), "next_close": c.next_close.isoformat(),
                "_next_close_dt": c.next_close, "_now_dt": c.timestamp}

    def account(self):
        a = self.trading.get_account()
        equity, last = float(a.equity), float(a.last_equity)
        return {"equity": equity, "cash": float(a.cash), "buying_power": float(a.buying_power),
                "start_of_day_equity": last, "day_pnl": equity - last,
                "day_pnl_pct": (equity - last) / last * 100 if last else 0.0}

    def positions(self):
        return [{"symbol": p.symbol, "qty": float(p.qty), "avg_entry": float(p.avg_entry_price),
                 "price": float(p.current_price), "market_value": float(p.market_value),
                 "unrealized_pnl": float(p.unrealized_pl),
                 "unrealized_pnl_pct": float(p.unrealized_plpc) * 100}
                for p in self.trading.get_all_positions()]

    # ---- market data ----------------------------------------------------
    def quote(self, symbol):
        q = self.data.get_stock_latest_quote(
            StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX))[symbol]
        return {"symbol": symbol, "bid": float(q.bid_price), "ask": float(q.ask_price)}

    def bars(self, symbol, minutes=5, count=60):
        start = datetime.now(timezone.utc) - timedelta(days=4)
        req = StockBarsRequest(symbol_or_symbols=symbol,
                               timeframe=TimeFrame(minutes, TimeFrameUnit.Minute),
                               start=start, feed=DataFeed.IEX)
        rows = self.data.get_stock_bars(req).data.get(symbol, [])[-count:]
        return [{"t": b.timestamp.strftime("%m-%d %H:%M"), "o": round(b.open, 2),
                 "h": round(b.high, 2), "l": round(b.low, 2), "c": round(b.close, 2),
                 "v": int(b.volume)} for b in rows]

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
    def market_order(self, symbol, qty, side):
        o = self.trading.submit_order(MarketOrderRequest(
            symbol=symbol, qty=qty,
            side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
            time_in_force=TimeInForce.DAY))
        return {"order_id": str(o.id), "status": str(o.status.value)}

    def close_position(self, symbol):
        self.trading.close_position(symbol)

    def close_all(self):
        self.trading.close_all_positions(cancel_orders=True)
