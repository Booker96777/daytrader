"""24/7 crypto levels and long-only setups. No broker imports.

Crypto has no cash open and no regular session, so VWAP resets at midnight ET
and momentum, EMA, and the rolling range run on the continuous bar stream.
Shorts are never emitted: Alpaca crypto is long-only.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from market import ema_series, vwap

ET = ZoneInfo("America/New_York")


def _as_et(ts):
    if ts.tzinfo is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return ts.astimezone(ET)


def round_price(price, increment=None):
    """Round to the asset's price increment, or to a precision that fits the price."""
    if price is None:
        return None
    value = float(price)
    if increment and float(increment) > 0:
        inc = float(increment)
        steps = round(value / inc)
        # Keep a stable decimal so 0.1 * n doesn't drift into binary noise.
        places = _decimal_places(inc)
        return round(steps * inc, places)
    if value >= 1000:
        return round(value, 2)
    if value >= 1:
        return round(value, 4)
    if value >= 0.01:
        return round(value, 6)
    return round(value, 8)


def _decimal_places(increment):
    text = f"{float(increment):.12f}".rstrip("0")
    if "." not in text:
        return 0
    return min(len(text.split(".", 1)[1]), 12)


def session_bars(bars, now):
    """Bars from the current ET calendar day. Includes the overnight hours."""
    now = now or datetime.now(timezone.utc)
    day = _as_et(now).date()
    return [b for b in bars if _as_et(b["t"]).date() == day]


def _quote_price(quote):
    if not quote:
        return None, None, None

    def px(key):
        value = quote.get(key)
        if value is None:
            return None
        value = float(value)
        return value if value > 0 else None

    bid, ask = px("bid"), px("ask")
    last = (bid + ask) / 2 if bid and ask else (ask or bid)
    return last, bid, ask


def summarize(bars, quote=None, now=None):
    """One pair's picture. VWAP is the current ET day; the clock is 24 hours."""
    now = now or datetime.now(timezone.utc)
    today = session_bars(bars, now)
    last, bid, ask = _quote_price(quote)
    if last is None and today:
        last = float(today[-1]["c"])
    base = {
        "last": round_price(last) if last is not None else None,
        "bid": bid, "ask": ask,
        "vwap": None, "vwap_dist_pct": None,
        "change_pct": None, "day_high": None, "day_low": None,
        "extension_atr": None, "rel_volume": None, "closes": [],
        "open": None,
    }
    if not today or last is None:
        return base
    vw = vwap(today)
    open_px = float(today[0]["o"])
    ranges = [float(b["h"]) - float(b["l"]) for b in today]
    avg_range = sum(ranges) / len(ranges) if ranges else 0
    vols = [float(b["v"]) for b in today]
    avg_vol = sum(vols) / len(vols) if vols else 0
    base.update({
        "last": round_price(last),
        "vwap": round_price(vw) if vw else None,
        "vwap_dist_pct": round((last / vw - 1) * 100, 2) if vw else None,
        "change_pct": round((last / open_px - 1) * 100, 2) if open_px else None,
        "day_high": round_price(max(float(b["h"]) for b in today)),
        "day_low": round_price(min(float(b["l"]) for b in today)),
        "extension_atr": round(abs(last - vw) / avg_range, 2) if vw and avg_range > 0 else None,
        "rel_volume": round(vols[-1] / avg_vol, 2) if avg_vol > 0 else None,
        "closes": [round_price(float(b["c"])) for b in today[-6:]],
        "open": round_price(open_px),
    })
    return base


def _param(params, key, default):
    if not params or params.get(key) is None:
        return default
    return params[key]


def _near(price, level, near_pct):
    if not price or level is None:
        return False
    return abs(price - level) / price * 100 <= near_pct + 1e-9


def _volume_ok(rel_volume, minimum):
    if rel_volume is None:
        return minimum <= 0
    return rel_volume + 1e-9 >= minimum


def _stop_target(price, anchor, increment=None):
    """Long stop just beyond `anchor`, target 1.5R. Never a short stop."""
    cushion = max(price * 0.0015, float(increment or 0))
    stop = min(float(anchor), price - cushion)
    if stop >= price:
        stop = price - cushion
    stop = round_price(stop, increment)
    if stop is None or stop >= price:
        stop = round_price(price - cushion, increment)
    risk = price - stop
    target = round_price(price + 1.5 * risk, increment)
    return stop, target


def _add(out, *, symbol, setup, price, anchor, quality, score, why, size_factor, increment):
    stop, target = _stop_target(price, anchor, increment)
    if stop is None or target is None or stop <= 0 or stop >= price or target <= price:
        return
    out.append({
        "symbol": symbol, "setup": setup, "side": "long", "quality": quality,
        "score": round(score, 1), "size_factor": size_factor,
        "entry": round_price(price, increment),
        "stop": stop, "target": target, "why": why,
    })


def signals_for(symbol, bars, summary, params=None, now=None, increment=None):
    """Ranked long-only setups. Full signals outrank near-misses of the same setup."""
    params = params or {}
    now = now or datetime.now(timezone.utc)
    last = summary.get("last")
    if not last:
        return []
    allow_near = bool(_param(params, "allow_near", True))
    near_pct = float(_param(params, "near_pct", 0.25))
    near_size = float(_param(params, "near_size", 0.5))
    min_rvol = float(_param(params, "min_rvol", 0.5))
    min_rvol_near = float(_param(params, "min_rvol_near", 0.0))
    n_bars = int(_param(params, "momentum_bars", 5))
    range_bars = int(_param(params, "rolling_range_bars", 30))
    ext_full = float(_param(params, "extension_full", 1.0))
    ext_near = float(_param(params, "extension_near", 0.6))

    # Momentum, EMA, and the rolling range use the continuous stream so a
    # setup can fire at 00:05 ET. VWAP extension uses the session summary.
    continuous = list(bars)
    if len(continuous) < 1:
        return []
    rvol = summary.get("rel_volume")
    vol_full = _volume_ok(rvol, min_rvol)
    vol_near = allow_near and _volume_ok(rvol, min_rvol_near)
    closes = [float(b["c"]) for b in continuous]
    prev = closes[-2] if len(closes) > 1 else closes[-1]
    out = []

    def emit(setup, anchor, full, near, score, why):
        if full and vol_full:
            _add(out, symbol=symbol, setup=setup, price=last, anchor=anchor,
                 quality="full", score=score, why=why, size_factor=1.0, increment=increment)
        elif (full or near) and vol_near:
            _add(out, symbol=symbol, setup=setup, price=last, anchor=anchor,
                 quality="near", score=score - 15, why="near " + why,
                 size_factor=near_size, increment=increment)

    if len(continuous) > range_bars:
        window = continuous[-(range_bars + 1):-1]
        range_high = max(float(b["h"]) for b in window)
        emit("rolling_range", range_high,
             last > range_high, _near(last, range_high, near_pct) and last <= range_high,
             74, f"break of the prior {range_bars}-bar range high")

    vwap_px = summary.get("vwap")
    if vwap_px:
        emit("vwap", vwap_px,
             prev < vwap_px <= last, _near(last, vwap_px, near_pct) and last >= prev,
             64, "VWAP reclaim")
        ext = summary.get("extension_atr")
        if ext is not None and last < vwap_px:
            stall = last >= prev
            emit("mean_reversion", min(float(continuous[-1]["l"]), last),
                 ext >= ext_full and stall, allow_near and ext >= ext_near,
                 52, f"extended {ext:.1f}x below VWAP")

    if len(continuous) > n_bars:
        window = continuous[-(n_bars + 1):-1]
        n_high = max(float(b["h"]) for b in window)
        emit("momentum", n_high,
             last > n_high, _near(last, n_high, near_pct) and last <= n_high,
             72, f"break of the prior {n_bars}-bar high")

    fast = ema_series(closes, 9)
    slow = ema_series(closes, 20)
    if len(fast) >= 2 and len(slow) >= 2:
        f_prev, f_now = fast[-2], fast[-1]
        s_prev, s_now = slow[-2], slow[-1]
        above_vwap = vwap_px is None or last >= vwap_px
        cross_up = f_prev <= s_prev and f_now > s_now and above_vwap
        near_up = (allow_near and f_now <= s_now and _near(f_now, s_now, near_pct)
                   and f_now > f_prev and above_vwap)
        emit("ema_cross", s_now, cross_up, near_up, 70, "EMA9 crossed above EMA20 with VWAP")
        trend_up = f_now > s_now and above_vwap
        bar_low = float(continuous[-1]["l"])
        emit("ema_pullback", bar_low,
             trend_up and bar_low <= f_now and last >= f_now,
             trend_up and _near(last, f_now, near_pct),
             68, "pullback to EMA9 in an uptrend")

    best = {}
    for sig in out:
        # Long only. A second copy of the same setup keeps the higher score.
        if sig["side"] != "long":
            continue
        key = sig["setup"]
        if key not in best or sig["score"] > best[key]["score"]:
            best[key] = sig
    return sorted(best.values(), key=lambda s: s["score"], reverse=True)


def rank_signals(rows):
    """Highest score first, across the whole crypto watchlist."""
    found = []
    for row in rows:
        found.extend(row.get("signals") or [])
    found.sort(key=lambda s: s["score"], reverse=True)
    return found


def ratchet_stop(plan, price):
    """Raise a long stop as price makes a new high. Never lowers it, never crosses price.

    Once the trade is 1R in favor the stop moves to breakeven, then trails one
    initial risk behind the peak. Alpaca crypto has no trailing-stop order type,
    so this ratchet is enforced in the engine and mirrored onto a GTC stop-limit.
    """
    if not plan or price is None:
        return plan
    price = float(price)
    if price <= 0:
        return plan
    entry = float(plan["entry"])
    risk = float(plan.get("initial_risk") or 0)
    peak = max(float(plan.get("peak") or entry), price)
    plan["peak"] = peak
    stop = float(plan["stop"])
    if risk > 0 and peak - entry >= risk and entry < price:
        stop = max(stop, entry)
    if risk > 0:
        trailed = peak - risk
        if stop < trailed < price:
            stop = trailed
    plan["stop"] = stop
    return plan


def stop_limit_prices(stop, increment=None):
    """Sell stop-limit sitting just under the software stop so a fast print can fill.

    Alpaca crypto stop-limits are GTC only. The limit has to be at or below the
    stop on a sell, or the order is rejected.
    """
    stop_px = round_price(stop, increment)
    tick = float(increment or 0)
    band = max(stop_px * 0.003, tick, stop_px * 0.0001)
    limit = round_price(stop_px - band, increment)
    if limit is None or limit >= stop_px:
        nudge = tick if tick > 0 else stop_px * 0.001
        limit = round_price(stop_px - nudge, increment)
    if limit is None or limit <= 0 or limit >= stop_px:
        limit = round_price(stop_px * 0.997, increment)
    if limit >= stop_px:
        limit = stop_px
    return stop_px, limit
