"""24/7 crypto levels and long-only setups. No broker imports.

Crypto has no cash open and no regular session, so VWAP resets at midnight ET
and momentum, EMA, and the rolling range run on the continuous bar stream.
The stream is higher-timeframe bars (15 minutes by default), not 1-minute
noise. Shorts are never emitted: Alpaca crypto is long-only.

Stops are sized off ATR and then clamped to a fee-aware floor and cap. A
0.15% stop is inside the spread and the round-trip taker fee, so it is not
a setup. Near-misses are not setups either.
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


def _volume_ok(rel_volume, minimum):
    if rel_volume is None:
        return minimum <= 0
    return rel_volume + 1e-9 >= minimum


def atr(bars, period=14):
    """Wilder-style average true range over the last `period` bars.

    A short series still returns the mean of the true ranges it has, so a
    brand-new watchlist symbol is not stuck without a stop width. The caller
    clamps that width to the fee floor and the cap.
    """
    if not bars:
        return None
    period = max(int(period or 1), 1)
    prev_close = None
    ranges = []
    for bar in bars:
        high = float(bar["h"])
        low = float(bar["l"])
        close = float(bar["c"])
        if prev_close is None:
            true_range = high - low
        else:
            true_range = max(high - low, abs(high - prev_close), abs(low - prev_close))
        ranges.append(true_range)
        prev_close = close
    window = ranges[-period:]
    if not window:
        return None
    return sum(window) / len(window)


def _spread_pct(summary):
    bid, ask = summary.get("bid"), summary.get("ask")
    if not bid or not ask:
        return None
    bid, ask = float(bid), float(ask)
    mid = (bid + ask) / 2 if bid and ask else 0
    if mid <= 0 or ask < bid:
        return None
    return (ask - bid) / mid * 100


def trend_allows(bars, summary, params=None):
    """Long-only regime: price above a rising higher-timeframe EMA and VWAP.

    A falling EMA, a price under that EMA, or a price under the session VWAP
    is a downtrend. Buying it is how the book caught falling knives.
    """
    params = params or {}
    last = summary.get("last")
    if last is None:
        return False
    closes = [float(b["c"]) for b in bars or []]
    fast_n = int(_param(params, "ema_fast", 9))
    slow_n = int(_param(params, "ema_slow", 20))
    slope_n = max(int(_param(params, "ema_slope_bars", 3)), 1)
    if len(closes) < slow_n + slope_n:
        return False
    fast = ema_series(closes, fast_n)
    slow = ema_series(closes, slow_n)
    if len(fast) < 1 or len(slow) < slope_n + 1:
        return False
    last = float(last)
    if last <= slow[-1] or fast[-1] <= slow[-1]:
        return False
    if slow[-1] <= slow[-1 - slope_n]:
        return False
    vwap_px = summary.get("vwap")
    if vwap_px is None or last < float(vwap_px):
        return False
    return True


def stop_and_target(price, anchor, bars, params=None, increment=None):
    """Fee-aware long stop and target.

    Distance is the largest of the stop floor, ATR times its multiple, and
    the distance back through the broken level, then capped. A level that
    sits further than the cap is skipped: a stop inside that level does not
    honor the setup. The target is at least `target_r` (and at least 2R),
    and it has to clear round-trip taker fees, the spread buffer, and the
    minimum target percent.
    """
    params = params or {}
    price = float(price)
    if price <= 0:
        return None, None
    floor_pct = float(_param(params, "min_stop_pct", 1.5))
    cap_pct = float(_param(params, "max_stop_pct", 3.0))
    if cap_pct < floor_pct:
        cap_pct = floor_pct
    atr_mult = float(_param(params, "atr_mult", 1.5))
    atr_period = int(_param(params, "atr_period", 14))
    min_rr = float(_param(params, "min_reward_risk", 2.0))
    target_r = float(_param(params, "target_r", 2.5))
    if target_r < min_rr:
        target_r = min_rr
    min_target_pct = float(_param(params, "min_target_pct", 2.5))
    fee = float(_param(params, "taker_fee_pct", 0.25))
    spread_buf = float(_param(params, "spread_buffer_pct", 0.10))
    round_trip = 2 * fee + spread_buf

    floor = price * floor_pct / 100
    cap = price * cap_pct / 100
    volatility = atr(bars, atr_period)
    atr_dist = (volatility or 0) * atr_mult
    structural = 0.0
    if anchor is not None:
        structural = price - float(anchor)
        if structural < 0:
            structural = 0.0
    if structural > cap:
        return None, None
    dist = max(floor, atr_dist, structural)
    if dist > cap:
        dist = cap
    stop = round_price(price - dist, increment)
    if stop is None or stop <= 0 or stop >= price:
        return None, None
    risk = price - stop
    # Rounding can shave the floor. Step one tick further rather than ship a
    # stop that is back inside the fee band.
    if risk + price * 1e-8 < floor:
        tick = float(increment or 0)
        if tick <= 0:
            tick = floor * 0.001
        stop = round_price(float(stop) - tick, increment)
        if stop is None or stop <= 0 or stop >= price:
            return None, None
        risk = price - stop
    if risk > cap * 1.02:
        return None, None
    reward = max(target_r * risk, price * min_target_pct / 100, price * round_trip / 100)
    if reward < min_rr * risk:
        reward = min_rr * risk
    target = round_price(price + reward, increment)
    if target is None or target <= price:
        return None, None
    if (target - price) + 1e-9 < min_rr * risk:
        return None, None
    if (target - price) / price * 100 + 1e-9 < max(round_trip, min_target_pct):
        return None, None
    return stop, target


def _add(out, *, symbol, setup, price, anchor, score, why, bars, params, increment):
    stop, target = stop_and_target(price, anchor, bars, params, increment)
    if stop is None or target is None or stop <= 0 or stop >= price or target <= price:
        return
    entry = round_price(price, increment)
    risk = entry - stop
    reward = target - entry
    out.append({
        "symbol": symbol, "setup": setup, "side": "long", "quality": "full",
        "score": round(score, 1), "size_factor": 1.0,
        "entry": entry, "stop": stop, "target": target, "why": why,
        "stop_pct": round(risk / entry * 100, 3) if entry else None,
        "target_pct": round(reward / entry * 100, 3) if entry else None,
        "reward_risk": round(reward / risk, 3) if risk else None,
    })


def signals_for(symbol, bars, summary, params=None, now=None, increment=None):
    """Ranked long-only full setups. Near-misses and downtrends are not signals."""
    params = params or {}
    last = summary.get("last")
    if not last:
        return []
    continuous = list(bars or [])
    if not continuous:
        return []
    max_spread = float(_param(params, "max_spread_pct", 0.20))
    spread = _spread_pct(summary)
    if spread is not None and spread > max_spread + 1e-9:
        return []
    if bool(_param(params, "require_trend", True)) and not trend_allows(continuous, summary, params):
        return []

    min_rvol = float(_param(params, "min_rvol", 1.0))
    if not _volume_ok(summary.get("rel_volume"), min_rvol):
        return []
    n_bars = int(_param(params, "momentum_bars", 8))
    range_bars = int(_param(params, "rolling_range_bars", 20))
    fast_n = int(_param(params, "ema_fast", 9))
    slow_n = int(_param(params, "ema_slow", 20))
    closes = [float(b["c"]) for b in continuous]
    prev = closes[-2] if len(closes) > 1 else closes[-1]
    out = []

    def emit(setup, anchor, full, score, why):
        # `allow_near` is ignored. A tag of the level is not a trade.
        if not full:
            return
        _add(out, symbol=symbol, setup=setup, price=last, anchor=anchor,
             score=score, why=why, bars=continuous, params=params, increment=increment)

    if len(continuous) > range_bars:
        window = continuous[-(range_bars + 1):-1]
        range_high = max(float(b["h"]) for b in window)
        emit("rolling_range", range_high, last > range_high,
             74, f"break of the prior {range_bars}-bar range high")

    vwap_px = summary.get("vwap")
    if vwap_px:
        emit("vwap", vwap_px, prev < vwap_px <= last, 64, "VWAP reclaim")

    if len(continuous) > n_bars:
        window = continuous[-(n_bars + 1):-1]
        n_high = max(float(b["h"]) for b in window)
        emit("momentum", n_high, last > n_high,
             72, f"break of the prior {n_bars}-bar high")

    fast = ema_series(closes, fast_n)
    slow = ema_series(closes, slow_n)
    if len(fast) >= 2 and len(slow) >= 2:
        f_prev, f_now = fast[-2], fast[-1]
        s_prev, s_now = slow[-2], slow[-1]
        above_vwap = vwap_px is None or last >= float(vwap_px)
        cross_up = f_prev <= s_prev and f_now > s_now and above_vwap
        emit("ema_cross", s_now, cross_up, 70, "EMA crossed above the slow EMA with VWAP")
        trend_up = f_now > s_now and above_vwap
        bar_low = float(continuous[-1]["l"])
        emit("ema_pullback", bar_low,
             trend_up and bar_low <= f_now and last >= f_now,
             68, "pullback to the fast EMA in an uptrend")

    best = {}
    for sig in out:
        if sig["side"] != "long" or sig.get("quality") != "full":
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


def ratchet_stop(plan, price, arm_pct=None):
    """Trail a long stop only after the trade has cleared fees and spread.

    Until the peak is `arm_pct` above the entry (default 1.25%), the stop
    stays at the original wide level. Noise wicks do not ratchet it. Once
    armed, the stop trails one initial risk behind the peak. It never loosens
    and never crosses the price. There is no snap to breakeven: that snap is
    what turned a 0.15% stop into an instant exit.

    Alpaca crypto has no trailing-stop order type, so this ratchet is enforced
    in the engine and mirrored onto a GTC stop-limit.
    """
    if not plan or price is None:
        return plan
    price = float(price)
    if price <= 0:
        return plan
    if arm_pct is None:
        import config
        arm_pct = config.CRYPTO_TRAIL_ARM_PCT
    arm_pct = float(arm_pct or 0)
    entry = float(plan["entry"])
    risk = float(plan.get("initial_risk") or 0)
    peak = max(float(plan.get("peak") or entry), price)
    plan["peak"] = peak
    if entry <= 0:
        return plan
    gain_pct = (peak - entry) / entry * 100
    if gain_pct + 1e-9 < arm_pct:
        return plan
    stop = float(plan["stop"])
    if risk > 0:
        trailed = peak - risk
        if stop < trailed < price:
            stop = trailed
    plan["stop"] = stop
    return plan


def stop_limit_prices(stop, increment=None, band_pct=None):
    """Sell stop-limit under the software stop so a fast print can still fill.

    Alpaca crypto has no stop-market and no OCO. The resting order is a GTC
    stop-limit backstop for the gap between cycles; the engine still sends an
    IOC market sell when it sees the stop or the target. The limit has to be
    at or below the stop on a sell, or the order is rejected. The band is wide
    enough (default 0.5%) that a fast move is more likely to fill the limit,
    without turning the backstop into the primary exit.
    """
    if band_pct is None:
        import config
        band_pct = config.CRYPTO_STOP_LIMIT_BAND_PCT
    stop_px = round_price(stop, increment)
    tick = float(increment or 0)
    band = max(stop_px * float(band_pct or 0) / 100, tick, stop_px * 0.0001)
    limit = round_price(stop_px - band, increment)
    if limit is None or limit >= stop_px:
        nudge = tick if tick > 0 else stop_px * 0.001
        limit = round_price(stop_px - nudge, increment)
    if limit is None or limit <= 0 or limit >= stop_px:
        limit = round_price(stop_px * 0.997, increment)
    if limit >= stop_px:
        limit = stop_px
    return stop_px, limit
