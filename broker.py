"""Thin wrapper around Alpaca: market data, account info, and orders."""
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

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

TICK = Decimal("0.01")


def _pennies(value, rounding):
    """Dollar amount snapped to a cent in `rounding` direction."""
    amount = (Decimal(str(value)) / TICK).to_integral_value(rounding=rounding) * TICK
    return Decimal(format(amount, ".2f"))


def penny_stop(order_side, stop):
    """Penny stop rounded away from the fill so it stays protective.

    `order_side` is the stop order's side: sell protects a long and rounds
    down, buy protects a short and rounds up. Half-up rounding can land a
    long stop on the wrong side of Alpaca's one-cent rule.
    """
    rounding = ROUND_FLOOR if order_side == "sell" else ROUND_CEILING
    return float(_pennies(stop, rounding))


def fit_stop(side, stop, bid=None, ask=None):
    """Stop that Alpaca will accept against the live quote, or a reason to block.

    A buy market order is expected to fill at the ask, a sell at the bid. The
    bracket stop has to be at least one cent beyond that price. A stop already
    on the safe side is kept (rounded away from the market). A stop that misses
    the rule by at most one cent is nudged onto the valid tick. A stop the
    market has already traded through is an invalidated setup: return a reason
    and do not send the order.
    """
    if side not in ("buy", "sell"):
        return None, "Side must be buy or sell."
    try:
        raw = Decimal(str(stop))
    except (ArithmeticError, TypeError, ValueError):
        return None, "Stop price must be a number."
    quoted = ask if side == "buy" else bid
    if quoted is None:
        return None, "No live quote to validate the stop against."
    try:
        ref = _pennies(quoted, ROUND_HALF_UP)
    except (ArithmeticError, TypeError, ValueError):
        return None, "No live quote to validate the stop against."
    # The stop order itself is the opposite of the entry side.
    exit_side = "sell" if side == "buy" else "buy"
    candidate = _pennies(raw, ROUND_FLOOR if exit_side == "sell" else ROUND_CEILING)
    if side == "buy":
        limit = ref - TICK
        if candidate <= limit:
            return float(candidate), None
        if candidate - limit <= TICK:
            return float(limit), None
        return None, (
            f"Long stop {candidate:.2f} is not at least 0.01 below the live ask {ref:.2f}. "
            "Setup invalidated by the live quote."
        )
    limit = ref + TICK
    if candidate >= limit:
        return float(candidate), None
    if limit - candidate <= TICK:
        return float(limit), None
    return None, (
        f"Short stop {candidate:.2f} is not at least 0.01 above the live bid {ref:.2f}. "
        "Setup invalidated by the live quote."
    )


def _error_body(exc):
    text = str(exc).strip()
    try:
        body = json.loads(text)
        if isinstance(body, dict):
            return body
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            body = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
        if isinstance(body, dict):
            return body
    return None


def held_for_orders(exc):
    """True when Alpaca rejected the order because a resting order holds the shares."""
    body = _error_body(exc)
    if body and str(body.get("code")) == "40310000":
        return True
    text = str(exc)
    return "held_for_orders" in text or "insufficient qty available" in text


def stop_rejection_base(exc):
    """Alpaca's expected fill when it rejects a bracket stop, or None."""
    body = _error_body(exc)
    if not body:
        return None
    message = str(body.get("message") or "")
    if str(body.get("code")) != "42210000" and "stop_loss.stop_price" not in message:
        return None
    raw = body.get("base_price")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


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
        exit_side = "sell" if side == "buy" else "buy"
        kwargs["order_class"] = OrderClass.OTO
        kwargs["stop_loss"] = StopLossRequest(stop_price=penny_stop(exit_side, stop))
    return MarketOrderRequest(**kwargs)


def build_stop_request(symbol, qty, side, stop):
    """Standalone stop to re-arm protection after a partial exit. `side` is the exit side."""
    return StopOrderRequest(
        symbol=symbol, qty=qty,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.DAY,
        stop_price=penny_stop(side, stop),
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

    def _open_order_list(self, symbol=None):
        """Open orders, including nested stop legs of a filled OTO parent."""
        found = []
        for nested in (False, True):
            try:
                params = {
                    "status": QueryOrderStatus.OPEN,
                    "nested": nested,
                    "limit": 50 if symbol else 500,
                }
                if symbol is not None:
                    params["symbols"] = [symbol]
                batch = self.trading.get_orders(GetOrdersRequest(**params))
            except Exception:
                continue
            found.extend(batch or [])
        return found

    @staticmethod
    def _child_orders(order):
        if isinstance(order, dict):
            return list(order.get("legs") or [])
        return list(getattr(order, "legs", None) or [])

    @staticmethod
    def _order_id(order):
        if isinstance(order, dict):
            return order.get("id")
        return getattr(order, "id", None)

    def _cancel_orders(self, orders):
        seen = set()
        pending = list(orders or [])
        while pending:
            order = pending.pop()
            pending.extend(self._child_orders(order))
            oid = self._order_id(order)
            if oid is None or oid in seen:
                continue
            seen.add(oid)
            try:
                self.trading.cancel_order_by_id(oid)
            except Exception:
                pass

    def cancel_open_orders(self, symbol):
        """Cancel resting orders on one symbol so an exit can't fill twice (stop + market)."""
        self._cancel_orders(self._open_order_list(symbol.upper()))

    def _delete_position(self, symbol, qty=None):
        """Close via the positions API. cancel_orders releases shares a stop is holding.

        alpaca-py's ClosePositionRequest drops cancel_orders, so the flag is sent
        on the DELETE query string, which is what the REST API actually honors.
        """
        params = {"cancel_orders": True}
        if qty is not None:
            params["qty"] = str(int(qty))
        return self.trading.delete(f"/positions/{symbol}", params)

    @staticmethod
    def _order_ack(raw):
        if isinstance(raw, dict):
            status = raw.get("status", "submitted")
            return {"order_id": str(raw.get("id", "close-position")), "status": str(status)}
        if raw is None:
            return {"order_id": "close-position", "status": "submitted"}
        status = getattr(raw, "status", "submitted")
        status = getattr(status, "value", status)
        return {"order_id": str(getattr(raw, "id", "close-position")), "status": str(status)}

    def close_position(self, symbol, qty=None):
        """Flatten one symbol, or `qty` shares of it. Cancels a resting stop first.

        The positions DELETE with cancel_orders=true is what frees shares a
        stop still holds. If that delete still reports the shares as held,
        cancel again and retry once.
        """
        symbol = symbol.upper()
        self.cancel_open_orders(symbol)
        try:
            raw = self._delete_position(symbol, qty)
        except Exception as e:
            if not held_for_orders(e):
                raise
            self.cancel_open_orders(symbol)
            raw = self._delete_position(symbol, qty)
        return self._order_ack(raw)

    def close_all(self):
        """Flatten every position. Resting stops are cancelled so they can't hold the shares."""
        self._cancel_orders(self._open_order_list())
        self.trading.close_all_positions(cancel_orders=True)
