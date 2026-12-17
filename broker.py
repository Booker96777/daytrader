"""Thin wrapper around Alpaca: market data, account info, and orders.

Equity orders can carry a broker-side bracket stop. Crypto cannot: Alpaca's
SDK allows crypto order types market, limit, and stop_limit only, order class
simple only, and time-in-force gtc or ioc. Market crypto orders are IOC.
Protective stops are a GTC stop-limit plus a software check every crypto cycle.
"""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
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
import crypto_risk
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



def _stock_signal_params():
    """config.SIGNALS plus any entry-filter tweak the nightly review accepted."""
    try:
        import learning
        return learning.stock_signal_params()
    except Exception:
        return config.SIGNALS


def _crypto_signal_params():
    """config.crypto_signal_params() plus any accepted entry-filter tweak."""
    try:
        import learning
        return learning.crypto_signal_params()
    except Exception:
        return config.crypto_signal_params()


class _ExactQtyOrder:
    """Alpaca order whose qty is a decimal string, not a binary float.

    The SDK types qty as float. `json` then emits whatever binary value that
    float is, and Alpaca rejects quantities that are not a multiple of the
    asset increment. `to_request_fields` is the dict `submit_order` posts.
    """

    def __init__(self, order, qty_text):
        self._order = order
        self._qty_text = qty_text

    def to_request_fields(self):
        data = self._order.to_request_fields()
        data["qty"] = self._qty_text
        return data


def exact_qty_fields(order, qty_text):
    """Request body with `qty` forced to the exact decimal string."""
    return _ExactQtyOrder(order, qty_text).to_request_fields()


def build_crypto_order(symbol, qty, side, increment=None):
    """Crypto market order. IOC, simple class, no bracket and no position_intent.

    DAY, stop-market, trailing stops, and OTO/OCO/bracket are rejected for crypto.
    `qty` is floored to `increment` so the float on the request matches a valid
    multiple. Submit through `_ExactQtyOrder` to send the decimal string.
    """
    if side not in ("buy", "sell"):
        raise ValueError("side must be buy or sell")
    cleaned = crypto_risk.quantize_qty(qty, increment)
    if cleaned <= 0:
        raise ValueError("qty must be positive")
    return MarketOrderRequest(
        symbol=config.normalize_crypto_symbol(symbol),
        qty=cleaned,
        side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
        time_in_force=TimeInForce.IOC,
    )


def build_crypto_stop_limit(symbol, qty, stop_price, limit_price, increment=None):
    """GTC sell stop-limit. The only broker-side protective order crypto supports."""
    cleaned = crypto_risk.quantize_qty(qty, increment)
    if cleaned <= 0:
        raise ValueError("qty must be positive")
    return StopLimitOrderRequest(
        symbol=config.normalize_crypto_symbol(symbol),
        qty=cleaned,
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


def _crypto_bar_value(bar, *names):
    """First present field. Alpaca objects use full names; dicts may use either."""
    if isinstance(bar, dict):
        for name in names:
            if name in bar and bar[name] is not None:
                return bar[name]
        return None
    for name in names:
        value = getattr(bar, name, None)
        if value is not None:
            return value
    return None


def _crypto_bar_time(value):
    """Timezone-aware bar time. Naive values are UTC, which is what Alpaca sends."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"crypto bar timestamp {value!r} is not a datetime") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    raise TypeError(f"crypto bar timestamp must be a datetime, got {type(value).__name__}")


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
        out = {"equity": equity, "cash": float(a.cash), "buying_power": float(a.buying_power),
               "start_of_day_equity": last, "day_pnl": equity - last,
               "day_pnl_pct": (equity - last) / last * 100 if last else 0.0,
               "shorting_enabled": bool(getattr(a, "shorting_enabled", False)),
               "multiplier": multiplier,
               "daytrading_buying_power": float(getattr(a, "daytrading_buying_power", 0) or 0),
               "pattern_day_trader": bool(getattr(a, "pattern_day_trader", False)),
               "daytrade_count": int(getattr(a, "daytrade_count", 0) or 0),
               "trading_blocked": bool(getattr(a, "trading_blocked", False)),
               "account_blocked": bool(getattr(a, "account_blocked", False)),
               "account_number": str(getattr(a, "account_number", "") or ""),
               "account_id": str(getattr(a, "id", "") or "")}
        # Crypto cannot use margin. This is the USD figure Alpaca will actually
        # check, and it is often below equity buying power.
        raw_cash = getattr(a, "non_marginable_buying_power", None)
        if raw_cash is not None and str(raw_cash).strip() != "":
            try:
                out["non_marginable_buying_power"] = float(raw_cash)
            except (TypeError, ValueError):
                pass
        return out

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

    def historical_stock_bars(self, symbols, days, minutes=1):
        """1-minute (or `minutes`) bars for a backtest. Timestamps stay aware.

        Same Alpaca request as the live snapshot. Read only: no orders.
        """
        raw = self._fetch_bars(symbols, minutes, days=max(int(days), 1))
        return {symbol: [self._level_bar(bar) for bar in rows] for symbol, rows in raw.items()}

    @staticmethod
    def _public_bar(b):
        return {"t": b.timestamp.strftime("%m-%d %H:%M"), "o": round(float(b.open), 2),
                "h": round(float(b.high), 2), "l": round(float(b.low), 2),
                "c": round(float(b.close), 2), "v": int(b.volume)}

    @staticmethod
    def _level_bar(b):
        # Whole shares. Crypto uses _crypto_level_bar so a 0.4 BTC bar is not cut to 0.
        return {"t": b.timestamp, "o": float(b.open), "h": float(b.high),
                "l": float(b.low), "c": float(b.close), "v": int(b.volume)}

    @staticmethod
    def _crypto_level_bar(bar):
        """Alpaca crypto bar, object or dict, as t/o/h/l/c/v.

        `_level_bar` lives on Broker and truncates volume to a share count.
        Crypto volume is the base-asset amount and is often below 1. Cutting
        it to an int zeroes the bar, which drops VWAP and blocks the
        relative-volume gate on a full setup.
        """
        raw_time = _crypto_bar_value(bar, "t", "timestamp")
        if raw_time is None:
            raise ValueError("crypto bar is missing a timestamp")
        try:
            open_ = float(_crypto_bar_value(bar, "o", "open"))
            high = float(_crypto_bar_value(bar, "h", "high"))
            low = float(_crypto_bar_value(bar, "l", "low"))
            close = float(_crypto_bar_value(bar, "c", "close"))
        except (TypeError, ValueError) as exc:
            raise ValueError("crypto bar is missing OHLC prices") from exc
        raw_volume = _crypto_bar_value(bar, "v", "volume")
        try:
            volume = 0.0 if raw_volume is None else float(raw_volume)
        except (TypeError, ValueError):
            volume = 0.0
        if volume < 0:
            volume = 0.0
        return {
            "t": _crypto_bar_time(raw_time),
            "o": open_, "h": high, "l": low, "c": close, "v": volume,
        }

    def watchlist_snapshot(self, symbols, now=None):
        """VWAP, opening range, 1-minute setup scores, and quotes. Two data requests."""
        symbols = [s.upper() for s in symbols]
        # Two sessions of 1-minute bars covers the prior close (gap) and today's open.
        # Monday reaches back to Friday. One multi-symbol request, paginated by the client.
        raw = self._fetch_bars(symbols, minutes=1, days=4)
        qs = self.quotes(symbols)
        when = now or datetime.now(timezone.utc)
        rows = []
        bars_by_sym = {}
        for s in symbols:
            bars = [self._level_bar(b) for b in raw.get(s, [])]
            bars_by_sym[s] = bars
            info = market.summarize(bars, qs.get(s), now=when,
                                    opening_range_minutes=config.OPENING_RANGE_MINUTES)
            info["symbol"] = s
            info["shortable"] = self._easy_to_short(s)
            rows.append(info)
        bench = market.benchmark_change(rows)
        sig_params = _stock_signal_params()
        for info in rows:
            s = info["symbol"]
            info["benchmark_change_pct"] = bench
            info["signals"] = market.signals_for(
                s, bars_by_sym[s], info, sig_params, now=when,
                benchmark_change_pct=bench)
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

    def fill_activities(self, after=None, page_token=None, page_size=100):
        """Every real fill (partial fills too) from Alpaca's FILL account activities.

        Oldest first. page_token is the id of the last fill already seen, so a
        caller can resume exactly where it stopped. Used by virtual_books to
        keep the Stocks and Crypto paper balances.
        """
        params = {"direction": "asc", "page_size": page_size}
        if page_token:
            params["page_token"] = page_token
        elif after:
            params["after"] = after.isoformat() if hasattr(after, "isoformat") else str(after)
        raw = self.trading.get("/account/activities/FILL", params) or []
        out = []
        for a in raw:
            if not isinstance(a, dict):
                continue
            out.append({
                "id": a.get("id"),
                "symbol": a.get("symbol"),
                "side": str(a.get("side") or "").lower(),
                "qty": float(a.get("qty") or 0),
                "price": float(a.get("price") or 0),
                "time": a.get("transaction_time"),
                "order_id": a.get("order_id"),
                "type": a.get("type"),
            })
        return out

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

    def replace_stop(self, symbol, qty, side, stop):
        """Cancel resting orders on symbol and place an updated stop order.

        Retries once after a short pause if Alpaca has not yet released the
        shares from the cancelled order.
        """
        symbol = symbol.upper()
        with _MUTATION:
            self.cancel_open_orders(symbol)
            try:
                o = self.trading.submit_order(build_stop_request(symbol, qty, side, stop))
            except Exception as e:
                if not held_for_orders(e):
                    raise
                time.sleep(0.25)
                self.cancel_open_orders(symbol)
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
        cancel again and retry once. Crypto closes go through close_crypto_position
        so a slash in BTC/USD is URL-encoded.
        """
        symbol = symbol.upper()
        with _MUTATION:
            self.cancel_open_orders(symbol)
            try:
                raw = self._delete_position(symbol, qty)
            except Exception as e:
                if not held_for_orders(e):
                    raise
                time.sleep(0.25)
                self.cancel_open_orders(symbol)
                raw = self._delete_position(symbol, qty)
            return self._order_ack(raw)

    def close_all(self):
        """Flatten every position, equities and crypto. Resting stops are cancelled first."""
        with _MUTATION:
            self._cancel_orders(self._open_order_list())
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

    def _crypto_bar_minutes(self):
        try:
            minutes = int(config.CRYPTO_BAR_MINUTES)
        except (TypeError, ValueError):
            minutes = 15
        return minutes if minutes > 0 else 15

    def _fetch_crypto_bars(self, symbols, minutes=None, hours=None):
        symbols = [config.normalize_crypto_symbol(s) for s in symbols if config.is_crypto_symbol(s)]
        if not symbols:
            return {}
        if minutes is None:
            minutes = self._crypto_bar_minutes()
        if hours is None:
            # Enough higher-timeframe bars for the slow EMA and ATR to settle.
            hours = max(72, int((minutes * 120) / 60) + 1)
        start = datetime.now(timezone.utc) - timedelta(hours=hours)
        req = CryptoBarsRequest(
            symbol_or_symbols=symbols,
            timeframe=TimeFrame(minutes, TimeFrameUnit.Minute),
            start=start)
        data = self.crypto_data.get_crypto_bars(req).data or {}
        return {s: data.get(s, []) for s in symbols}

    def historical_crypto_bars(self, symbols, days, minutes=None):
        """Higher-timeframe crypto bars for a backtest. Timestamps stay aware.

        Same request shape as the live crypto snapshot. Read only: no orders.
        Volume stays fractional, which the equity bar helper would truncate.
        """
        raw = self._fetch_crypto_bars(symbols, minutes=minutes, hours=max(int(days), 1) * 24)
        out = {}
        for symbol, rows in raw.items():
            out[symbol] = [self._crypto_level_bar(bar) for bar in rows if bar is not None]
        return out

    def crypto_watchlist_snapshot(self, symbols, now=None):
        """Higher-timeframe bars plus latest quotes, scored long-only.

        Signals use CRYPTO_BAR_MINUTES (15 by default), not the equity
        1-minute profile. Alpaca's crypto client returns Bar objects.
        `_level_bar` is the equity helper and truncates volume. Crypto bars
        go through `_crypto_level_bar`.
        """
        symbols = [config.normalize_crypto_symbol(s) for s in symbols if config.is_crypto_symbol(s)]
        minutes = self._crypto_bar_minutes()
        raw = self._fetch_crypto_bars(symbols, minutes=minutes)
        quotes = self.crypto_quotes(symbols)
        when = now or datetime.now(timezone.utc)
        params = _crypto_signal_params()
        rows = []
        for s in symbols:
            rules = self.crypto_asset_rules(s)
            bars = [self._crypto_level_bar(b) for b in (raw.get(s) or []) if b is not None]
            info = crypto_market.summarize(bars, quotes.get(s), now=when)
            info["symbol"] = s
            info["signals"] = [] if rules.get("tradable") is False else crypto_market.signals_for(
                s, bars, info, params, now=when, increment=rules.get("price_increment"))
            rows.append(info)
        return rows

    def _crypto_increment(self, symbol):
        try:
            return self.crypto_asset_rules(symbol).get("min_trade_increment")
        except Exception:
            return None

    def crypto_market_order(self, symbol, qty, side):
        increment = self._crypto_increment(symbol)
        order = build_crypto_order(symbol, qty, side, increment=increment)
        text = crypto_risk.format_qty(qty, increment)
        if text == "0":
            raise ValueError(f"Quantity {qty} is below the trade increment.")
        with _MUTATION:
            submitted = self.trading.submit_order(_ExactQtyOrder(order, text))
        status = submitted.status.value if hasattr(submitted.status, "value") else submitted.status
        return {"order_id": str(submitted.id), "status": str(status),
                "filled_qty": float(getattr(submitted, "filled_qty", 0) or 0)}

    def crypto_stop_limit(self, symbol, qty, stop_price, limit_price):
        increment = self._crypto_increment(symbol)
        order = build_crypto_stop_limit(
            symbol, qty, stop_price, limit_price, increment=increment)
        text = crypto_risk.format_qty(qty, increment)
        if text == "0":
            raise ValueError(f"Quantity {qty} is below the trade increment.")
        with _MUTATION:
            submitted = self.trading.submit_order(_ExactQtyOrder(order, text))
        status = submitted.status.value if hasattr(submitted.status, "value") else submitted.status
        return {"order_id": str(submitted.id), "status": str(status)}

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
