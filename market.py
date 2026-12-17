"""Intraday levels and setup scores. No broker imports.

The trading loop batches 1-minute bars once per cycle and passes them here so every
watchlist symbol is scored the same way. Near-misses are real signals with a smaller
size factor; the caller decides whether the active aggression profile keeps them.
"""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
RTH_CLOSE = time(16, 0)


def _as_et(ts):
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    if not isinstance(ts, datetime):
        raise TypeError(f"expected a timestamp, got {type(ts).__name__}")
    if ts.tzinfo is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return ts.astimezone(ET)


def _clock_time(value):
    """datetime.time from a time, a datetime, or 'HH:MM' / ISO text.

    Clock comparisons have to see two times. A raw string on either side
    raises TypeError ('<' not supported between datetime.time and str).
    """
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        text = value.strip()
        if "T" in text or len(text) > 8:
            return _as_et(text).time()
        hour, minute, *_rest = text.split(":")
        return time(int(hour), int(minute))
    raise TypeError(f"expected a clock time, got {type(value).__name__}")


def _or_end(minutes):
    """Clock time when the opening range finishes. 9:30 plus `minutes`."""
    minutes = max(int(minutes or 30), 1)
    end = datetime(2000, 1, 1, 9, 30) + timedelta(minutes=minutes)
    if _clock_time(end) > _clock_time(RTH_CLOSE):
        return RTH_CLOSE
    return end.time()


def rth_by_day(bars):
    """Regular-hours bars grouped by ET date. `bars` use t/o/h/l/c/v keys."""
    grouped = {}
    for b in bars:
        t = _as_et(b["t"])
        if not (_clock_time(RTH_OPEN) <= _clock_time(t) < _clock_time(RTH_CLOSE)):
            continue
        grouped.setdefault(t.date(), []).append(b)
    return grouped


def vwap(bars):
    """Session VWAP from typical price (high+low+close)/3, weighted by volume."""
    pv = vol = 0.0
    for b in bars:
        v = float(b["v"])
        if v <= 0:
            continue
        typical = (float(b["h"]) + float(b["l"]) + float(b["c"])) / 3.0
        pv += typical * v
        vol += v
    if vol <= 0:
        return None
    return pv / vol


def opening_range(bars, minutes=30):
    """High and low of the first `minutes` of the regular session. Default is 30."""
    end = _clock_time(_or_end(minutes))
    window = [b for b in bars if _clock_time(RTH_OPEN) <= _clock_time(_as_et(b["t"])) < end]
    if not window:
        return None, None
    return max(float(b["h"]) for b in window), min(float(b["l"]) for b in window)


def ema_series(values, period):
    """Exponential moving average. Empty until `period` values exist."""
    period = int(period)
    if period <= 0 or len(values) < period:
        return []
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    out = [ema]
    for value in values[period:]:
        ema = value * k + ema * (1 - k)
        out.append(ema)
    return out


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


def summarize(bars, quote=None, now=None, opening_range_minutes=30):
    """One symbol's session picture. `now` is timezone-aware; default is current UTC."""
    now = now or datetime.now(timezone.utc)
    now_et = _as_et(now)
    grouped = rth_by_day(bars)
    today = grouped.get(now_et.date(), [])
    prior_days = [d for d in grouped if d < now_et.date()]
    prior = grouped[max(prior_days)] if prior_days else []
    last, bid, ask = _quote_price(quote)
    if last is None and today:
        last = float(today[-1]["c"])

    prior_high = max(float(b["h"]) for b in prior) if prior else None
    prior_low = min(float(b["l"]) for b in prior) if prior else None
    prior_close = float(prior[-1]["c"]) if prior else None
    or_end = _or_end(opening_range_minutes)
    base = {
        "last": round(last, 2) if last is not None else None,
        "bid": bid, "ask": ask,
        "vwap": None, "vwap_dist_pct": None,
        "or_high": None, "or_low": None,
        "or_complete": _clock_time(now_et) >= _clock_time(or_end),
        "or_minutes": int(opening_range_minutes or 30),
        "change_pct": None, "day_high": None, "day_low": None,
        "extension_atr": None, "rel_volume": None, "closes": [],
        "open": None, "prior_close": round(prior_close, 2) if prior_close else None,
        "gap_pct": None,
        "prior_high": round(prior_high, 2) if prior_high is not None else None,
        "prior_low": round(prior_low, 2) if prior_low is not None else None,
    }
    if not today or last is None:
        return base

    vw = vwap(today)
    or_high, or_low = opening_range(today, opening_range_minutes)
    open_px = float(today[0]["o"])
    ranges = [float(b["h"]) - float(b["l"]) for b in today]
    avg_range = sum(ranges) / len(ranges) if ranges else 0
    vols = [float(b["v"]) for b in today]
    avg_vol = sum(vols) / len(vols) if vols else 0
    gap = (open_px / prior_close - 1) * 100 if prior_close else None
    base.update({
        "vwap": round(vw, 4) if vw else None,
        "vwap_dist_pct": round((last / vw - 1) * 100, 2) if vw else None,
        "or_high": round(or_high, 2) if or_high is not None else None,
        "or_low": round(or_low, 2) if or_low is not None else None,
        "change_pct": round((last / open_px - 1) * 100, 2) if open_px else None,
        "day_high": round(max(float(b["h"]) for b in today), 2),
        "day_low": round(min(float(b["l"]) for b in today), 2),
        "extension_atr": round(abs(last - vw) / avg_range, 2) if vw and avg_range > 0 else None,
        "rel_volume": round(vols[-1] / avg_vol, 2) if avg_vol > 0 else None,
        "closes": [round(float(b["c"]), 2) for b in today[-6:]],
        "open": round(open_px, 2),
        "gap_pct": round(gap, 2) if gap is not None else None,
    })
    return base


def format_snapshot(rows):
    """Compact text block for the model. One line per symbol, no candle dump."""
    lines = []
    for r in rows:
        sym = r.get("symbol", "?")
        flag = " ETB" if r.get("shortable") is True else (" not-shortable" if r.get("shortable") is False else "")
        if not r.get("last"):
            lines.append(f"{sym}: no session data{flag}")
            continue
        if r.get("or_high") is None:
            or_bit = "n/a"
        else:
            state = "complete" if r.get("or_complete") else "forming"
            or_bit = f"{r['or_low']:.2f}-{r['or_high']:.2f} {state}"
        ext = f" ext {r['extension_atr']:.1f}x" if r.get("extension_atr") is not None else ""
        rvol = f" rvol {r['rel_volume']:.1f}" if r.get("rel_volume") is not None else ""
        closes = ""
        if r.get("closes"):
            closes = " closes " + ",".join(f"{c:.2f}" for c in r["closes"])
        yday = ""
        if r.get("prior_high") is not None:
            yday = f" yday {r['prior_low']:.2f}-{r['prior_high']:.2f}"
        gap = f" gap {r['gap_pct']:+.2f}%" if r.get("gap_pct") is not None else ""
        ch = r.get("change_pct")
        vd = r.get("vwap_dist_pct")
        chs = f"{ch:+.2f}%" if ch is not None else "n/a"
        vds = f"{vd:+.2f}%" if vd is not None else "n/a"
        vw = f"{r['vwap']:.2f}" if r.get("vwap") is not None else "n/a"
        hi = f"{r['day_high']:.2f}" if r.get("day_high") is not None else "n/a"
        lo = f"{r['day_low']:.2f}" if r.get("day_low") is not None else "n/a"
        lines.append(
            f"{sym} {r['last']:.2f} ({chs} from open) vwap {vw} "
            f"({vds}) OR {or_bit}{gap}{yday} H/L {hi}/{lo}{ext}{rvol}{flag}{closes}"
        )
    return "\n".join(lines)


def format_signals(signals):
    """One line per ranked signal. `signals` is already best-first."""
    if not signals:
        return "(no ranked signal this cycle)"
    lines = []
    for s in signals:
        lines.append(
            f"{s['score']:.0f} {s['symbol']} {s['side']} {s['setup']} {s['quality']} "
            f"size x{s['size_factor']:.2f} stop {s['stop']:.2f} target {s['target']:.2f} "
            f"qty~{s.get('qty', '?')} — {s['why']}"
        )
    return "\n".join(lines)


# --- setup scoring -------------------------------------------------------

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


def _stop_target(side, price, anchor):
    """Stop just beyond `anchor`, at least one cent and a small cushion from price."""
    cushion = max(0.01, round(price * 0.0015, 2))
    if side == "long":
        stop = round(min(anchor, price - cushion), 2)
        if stop >= price:
            stop = round(price - cushion, 2)
        risk = price - stop
        target = round(price + 1.5 * risk, 2)
    else:
        stop = round(max(anchor, price + cushion), 2)
        if stop <= price:
            stop = round(price + cushion, 2)
        risk = stop - price
        target = round(price - 1.5 * risk, 2)
    return stop, target


def _add(out, *, symbol, setup, side, price, anchor, quality, score, why, size_factor):
    stop, target = _stop_target(side, price, anchor)
    out.append({
        "symbol": symbol, "setup": setup, "side": side, "quality": quality,
        "score": round(score, 1), "size_factor": size_factor, "entry": round(price, 2),
        "stop": stop, "target": target, "why": why,
    })


def benchmark_change(rows, benchmarks=("SPY", "QQQ")):
    """Average intraday % change from open across broad-market benchmarks."""
    vals = []
    want = {s.upper() for s in benchmarks}
    for row in rows or []:
        sym = str(row.get("symbol") or "").upper()
        chg = row.get("change_pct")
        if sym in want and chg is not None:
            try:
                vals.append(float(chg))
            except (TypeError, ValueError):
                continue
    return round(sum(vals) / len(vals), 4) if vals else None


def _before_or_break_cutoff(now, cutoff):
    """True when now in ET is strictly before the or_break entry cutoff."""
    if cutoff in (None, ""):
        return True
    if isinstance(cutoff, str):
        text = cutoff.strip().lower()
        if text in ("", "none", "off", "0", "false"):
            return True
    return _clock_time(_as_et(now)) < _clock_time(cutoff)


def _or_short_confirmed(today, or_low, confirm_bars):
    """Require confirm_bars consecutive completed closes strictly below OR low."""
    need = max(1, int(confirm_bars or 1))
    if len(today) < need:
        return False
    return all(float(b["c"]) < or_low for b in today[-need:])


def or_short_relative_weakness(symbol, summary, benchmark_change_pct, min_rw_pct=0.0):
    """True when symbol shows relative weakness vs the broad market (SPY/QQQ).

    Broad-market ETFs (SPY/QQQ) must themselves be red from the open; individual
    stocks must lag the benchmark by more than min_rw_pct. When no benchmark
    change is available, returns True so single-symbol callers stay compatible.
    """
    if benchmark_change_pct is None:
        return True
    sym_chg = summary.get("change_pct") if isinstance(summary, dict) else None
    if sym_chg is None:
        return False
    try:
        sym_chg = float(sym_chg)
        bench = float(benchmark_change_pct)
        margin = float(min_rw_pct or 0.0)
    except (TypeError, ValueError):
        return False
    if str(symbol or "").upper() in ("SPY", "QQQ"):
        return sym_chg < -margin
    return sym_chg < bench - margin


def ratchet_stock_stop(plan, price, arm_r=1.5, trail_r=1.0):
    """Trail an or_break stock stop (long or short) once profit reaches +arm_r R.

    Until peak (long) or trough (short) reaches arm_r * initial_risk from
    entry, the initial stop is untouched. Once armed, the stop trails trail_r
    * initial_risk behind the extreme. Never loosens the stop and never crosses
    the current price (stays at least $0.01 away).
    """
    if not plan or price is None:
        return plan
    try:
        price = float(price)
        entry = float(plan["entry"])
        current = float(plan["stop"])
        initial = float(plan.get("initial_stop", current))
    except (KeyError, TypeError, ValueError):
        return plan
    if price <= 0 or entry <= 0:
        return plan
    side = "short" if str(plan.get("side") or "long").lower() == "short" else "long"
    risk = float(plan.get("initial_risk") or abs(entry - initial))
    if risk <= 0:
        return plan
    plan["initial_risk"] = risk
    plan["initial_stop"] = initial
    arm = max(0.0, float(arm_r if arm_r is not None else 1.5))
    offset = max(0.0, float(trail_r if trail_r is not None else 1.0))

    if side == "long":
        peak = max(float(plan.get("peak") or entry), entry, price)
        plan["peak"] = peak
        if peak - entry + 1e-9 < arm * risk:
            return plan
        candidate = round(peak - offset * risk, 2)
        candidate = min(candidate, round(price - 0.01, 2))
        if candidate > current + 1e-9:
            plan["stop"] = candidate
            plan["trailed"] = True
        return plan

    trough = min(float(plan.get("trough") or entry), entry, price)
    plan["trough"] = trough
    if entry - trough + 1e-9 < arm * risk:
        return plan
    candidate = round(trough + offset * risk, 2)
    candidate = max(candidate, round(price + 0.01, 2))
    if candidate < current - 1e-9:
        plan["stop"] = candidate
        plan["trailed"] = True
    return plan


def signals_for(symbol, bars, summary, params=None, now=None, benchmark_change_pct=None):
    """Ranked setups for one symbol. Full signals outrank near-misses."""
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
    or_minutes = int(_param(params, "opening_range_minutes", summary.get("or_minutes") or 30))
    or_cutoff = params["or_break_cutoff"] if "or_break_cutoff" in params else time(12, 0)
    or_short_confirm = max(1, int(_param(params, "or_short_confirm_bars", 2)))
    or_short_require_rw = bool(_param(params, "or_short_require_rw", True))
    or_short_min_rw = float(_param(params, "or_short_min_rw_pct", 0.0))
    bench = (
        benchmark_change_pct
        if benchmark_change_pct is not None
        else summary.get("benchmark_change_pct")
    )
    n_bars = int(_param(params, "momentum_bars", 5))
    ext_full = float(_param(params, "extension_full", 1.0))
    ext_near = float(_param(params, "extension_near", 0.6))
    gap_min = float(_param(params, "gap_min_pct", 0.15))
    gap_window = int(_param(params, "gap_window_minutes", 45))

    grouped = rth_by_day(bars)
    today = grouped.get(_as_et(now).date(), [])
    if len(today) < 1:
        return []
    rvol = summary.get("rel_volume")
    vol_full = _volume_ok(rvol, min_rvol)
    vol_near = allow_near and _volume_ok(rvol, min_rvol_near)
    closes = [float(b["c"]) for b in today]
    prev = closes[-2] if len(closes) > 1 else closes[-1]
    out = []

    def emit(setup, side, anchor, full, near, score, why):
        if full and vol_full:
            _add(out, symbol=symbol, setup=setup, side=side, price=last, anchor=anchor,
                 quality="full", score=score, why=why, size_factor=1.0)
        elif (full or near) and vol_near:
            _add(out, symbol=symbol, setup=setup, side=side, price=last, anchor=anchor,
                 quality="near", score=score - 15, why="near " + why, size_factor=near_size)

    or_high, or_low = summary.get("or_high"), summary.get("or_low")
    or_done = bool(summary.get("or_complete"))
    if or_done and or_high is not None:
        if _before_or_break_cutoff(now, or_cutoff):
            emit("or_break", "long", or_high,
                 last > or_high, _near(last, or_high, near_pct) and last <= or_high,
                 74, f"{or_minutes}m opening-range breakout")
            short_held = last < or_low and _or_short_confirmed(today, or_low, or_short_confirm)
            short_rw = (
                True if not or_short_require_rw
                else or_short_relative_weakness(symbol, summary, bench, or_short_min_rw)
            )
            short_near = (
                or_short_confirm <= 1 and short_rw
                and _near(last, or_low, near_pct) and last >= or_low
            )
            if short_held and short_rw:
                emit("or_break", "short", or_low,
                     True, False,
                     74, f"{or_minutes}m opening-range breakdown (confirmed, weak vs market)")
            elif short_near:
                emit("or_break", "short", or_low,
                     False, True,
                     74, f"{or_minutes}m opening-range breakdown")
        # Continuation: already through the level, pulled back onto it, last bar resumes.
        if len(today) >= 3 and float(today[-3]["h"]) > or_high and float(today[-2]["l"]) <= or_high * 1.002:
            emit("continuation", "long", or_high,
                 last > or_high and last > prev, _near(last, or_high, near_pct),
                 66, "pullback to the broken opening-range high")
        if len(today) >= 3 and float(today[-3]["l"]) < or_low and float(today[-2]["h"]) >= or_low * 0.998:
            emit("continuation", "short", or_low,
                 last < or_low and last < prev, _near(last, or_low, near_pct),
                 66, "pullback to the broken opening-range low")
        day_high, day_low = summary.get("day_high"), summary.get("day_low")
        if day_high is not None and day_high > or_high:
            emit("failed_break", "short", day_high,
                 last < or_high, _near(last, or_high, near_pct),
                 60, "failed break back inside the opening range")
        if day_low is not None and day_low < or_low:
            emit("failed_break", "long", day_low,
                 last > or_low, _near(last, or_low, near_pct),
                 60, "failed breakdown back inside the opening range")

    vwap_px = summary.get("vwap")
    if vwap_px:
        emit("vwap", "long", vwap_px,
             prev < vwap_px <= last, _near(last, vwap_px, near_pct) and last >= prev,
             64, "VWAP reclaim")
        emit("vwap", "short", vwap_px,
             prev > vwap_px >= last, _near(last, vwap_px, near_pct) and last <= prev,
             64, "VWAP rejection")
        ext = summary.get("extension_atr")
        if ext is not None:
            stall_up = last <= prev
            stall_dn = last >= prev
            if last > vwap_px:
                emit("mean_reversion", "short", max(float(today[-1]["h"]), last),
                     ext >= ext_full and stall_up,
                     allow_near and ext >= ext_near,
                     52, f"extended {ext:.1f}x above VWAP")
            if last < vwap_px:
                emit("mean_reversion", "long", min(float(today[-1]["l"]), last),
                     ext >= ext_full and stall_dn,
                     allow_near and ext >= ext_near,
                     52, f"extended {ext:.1f}x below VWAP")

    if len(today) > n_bars:
        window = today[-(n_bars + 1):-1]
        n_high = max(float(b["h"]) for b in window)
        n_low = min(float(b["l"]) for b in window)
        emit("momentum", "long", n_high,
             last > n_high, _near(last, n_high, near_pct) and last <= n_high,
             72, f"break of the prior {n_bars}-bar high")
        emit("momentum", "short", n_low,
             last < n_low, _near(last, n_low, near_pct) and last >= n_low,
             72, f"break of the prior {n_bars}-bar low")

    fast = ema_series(closes, 9)
    slow = ema_series(closes, 20)
    if len(fast) >= 2 and len(slow) >= 2:
        # Align the shorter fast series to the end of the slow series.
        f_prev, f_now = fast[-2], fast[-1]
        s_prev, s_now = slow[-2], slow[-1]
        above_vwap = vwap_px is None or last >= vwap_px
        below_vwap = vwap_px is None or last <= vwap_px
        cross_up = f_prev <= s_prev and f_now > s_now and above_vwap
        cross_dn = f_prev >= s_prev and f_now < s_now and below_vwap
        near_up = allow_near and f_now <= s_now and _near(f_now, s_now, near_pct) and f_now > f_prev and above_vwap
        near_dn = allow_near and f_now >= s_now and _near(f_now, s_now, near_pct) and f_now < f_prev and below_vwap
        emit("ema_cross", "long", s_now, cross_up, near_up, 70, "EMA9 crossed above EMA20 with VWAP")
        emit("ema_cross", "short", s_now, cross_dn, near_dn, 70, "EMA9 crossed below EMA20 with VWAP")
        trend_up = f_now > s_now and above_vwap
        trend_dn = f_now < s_now and below_vwap
        bar_low, bar_high = float(today[-1]["l"]), float(today[-1]["h"])
        emit("ema_pullback", "long", bar_low,
             trend_up and bar_low <= f_now and last >= f_now,
             trend_up and _near(last, f_now, near_pct),
             68, "pullback to EMA9 in an uptrend")
        emit("ema_pullback", "short", bar_high,
             trend_dn and bar_high >= f_now and last <= f_now,
             trend_dn and _near(last, f_now, near_pct),
             68, "pullback to EMA9 in a downtrend")

    gap = summary.get("gap_pct")
    opened = summary.get("open")
    if gap is not None and opened and _in_gap_window(now, gap_window):
        small = allow_near and abs(gap) >= gap_min * 0.5
        if gap > 0:
            emit("gap_go", "long", opened, gap >= gap_min and last >= opened, small and last >= opened,
                 63, f"gap-and-go, gap {gap:+.2f}%")
            emit("gap_fade", "short", float(today[-1]["h"]),
                 gap >= gap_min and last < opened, small and last < opened,
                 58, f"gap-fade, gap {gap:+.2f}%")
        elif gap < 0:
            emit("gap_go", "short", opened, abs(gap) >= gap_min and last <= opened,
                 small and last <= opened, 63, f"gap-and-go, gap {gap:+.2f}%")
            emit("gap_fade", "long", float(today[-1]["l"]),
                 abs(gap) >= gap_min and last > opened, small and last > opened,
                 58, f"gap-fade, gap {gap:+.2f}%")

    # One signal per setup and side: the full one wins over the near-miss.
    best = {}
    for sig in out:
        key = (sig["setup"], sig["side"])
        if key not in best or sig["score"] > best[key]["score"]:
            best[key] = sig
    return sorted(best.values(), key=lambda s: s["score"], reverse=True)


def _in_gap_window(now, minutes):
    now_et = _as_et(now)
    end = datetime(2000, 1, 1, 9, 30) + timedelta(minutes=int(minutes))
    return _clock_time(RTH_OPEN) <= _clock_time(now_et) < _clock_time(end)


def rank_signals(rows, params=None, now=None, limit=None):
    """Best signal of each symbol first, then the rest, highest score first."""
    found = []
    for row in rows:
        found.extend(row.get("signals") or [])
    found.sort(key=lambda s: s["score"], reverse=True)
    if limit:
        return found[:limit]
    return found
