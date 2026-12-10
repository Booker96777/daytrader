"""Intraday levels computed from candles: session VWAP, opening range, prior day.

No broker imports. The trading loop batches bars once per cycle and passes them here
so every watchlist symbol is scored the same way.
"""
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)
OR_END = time(10, 0)
RTH_CLOSE = time(16, 0)


def _as_et(ts):
    if ts.tzinfo is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return ts.astimezone(ET)


def rth_by_day(bars):
    """Regular-hours bars grouped by ET date. `bars` use t/o/h/l/c/v keys."""
    grouped = {}
    for b in bars:
        t = _as_et(b["t"])
        if not (RTH_OPEN <= t.time() < RTH_CLOSE):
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


def opening_range(bars):
    """High and low of the 9:30–10:00 ET window. Incomplete if no bars yet."""
    window = [b for b in bars if _as_et(b["t"]).time() < OR_END]
    if not window:
        return None, None
    return max(float(b["h"]) for b in window), min(float(b["l"]) for b in window)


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
    base = {
        "last": round(last, 2) if last is not None else None,
        "bid": bid, "ask": ask,
        "vwap": None, "vwap_dist_pct": None,
        "or_high": None, "or_low": None,
        "or_complete": now_et.time() >= OR_END,
        "change_pct": None, "day_high": None, "day_low": None,
        "extension_atr": None, "rel_volume": None, "closes": [],
        "prior_high": round(prior_high, 2) if prior_high is not None else None,
        "prior_low": round(prior_low, 2) if prior_low is not None else None,
    }
    if not today or last is None:
        return base

    vw = vwap(today)
    or_high, or_low = opening_range(today)
    open_px = float(today[0]["o"])
    ranges = [float(b["h"]) - float(b["l"]) for b in today]
    avg_range = sum(ranges) / len(ranges) if ranges else 0
    vols = [float(b["v"]) for b in today]
    avg_vol = sum(vols) / len(vols) if vols else 0
    base.update({
        "vwap": round(vw, 2) if vw else None,
        "vwap_dist_pct": round((last / vw - 1) * 100, 2) if vw else None,
        "or_high": round(or_high, 2) if or_high is not None else None,
        "or_low": round(or_low, 2) if or_low is not None else None,
        "change_pct": round((last / open_px - 1) * 100, 2) if open_px else None,
        "day_high": round(max(float(b["h"]) for b in today), 2),
        "day_low": round(min(float(b["l"]) for b in today), 2),
        "extension_atr": round(abs(last - vw) / avg_range, 2) if vw and avg_range > 0 else None,
        "rel_volume": round(vols[-1] / avg_vol, 2) if avg_vol > 0 else None,
        "closes": [round(float(b["c"]), 2) for b in today[-6:]],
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
        ch = r.get("change_pct")
        vd = r.get("vwap_dist_pct")
        chs = f"{ch:+.2f}%" if ch is not None else "n/a"
        vds = f"{vd:+.2f}%" if vd is not None else "n/a"
        vw = f"{r['vwap']:.2f}" if r.get("vwap") is not None else "n/a"
        hi = f"{r['day_high']:.2f}" if r.get("day_high") is not None else "n/a"
        lo = f"{r['day_low']:.2f}" if r.get("day_low") is not None else "n/a"
        lines.append(
            f"{sym} {r['last']:.2f} ({chs} from open) vwap {vw} "
            f"({vds}) OR {or_bit}{yday} H/L {hi}/{lo}{ext}{rvol}{flag}{closes}"
        )
    return "\n".join(lines)
