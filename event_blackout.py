"""Event blackout for NEW stock entries: scheduled macro releases and earnings days.

Two independent checks, both limited to opening orders:
* Macro blackout (market-wide): no new stock entries from MACRO_BLACKOUT_MINUTES
  before to MACRO_BLACKOUT_MINUTES after a scheduled release. Covered releases
  (all times America/New_York):
    - FOMC rate decision, 2:00 PM ET, plus the 2:30 PM ET press conference. With
      the default 15 minutes that is one window from 1:45 PM to 2:45 PM ET.
    - FOMC minutes, 2:00 PM ET (1:45 PM to 2:15 PM ET by default).
    - CPI, Employment Situation (NFP / jobs) and PCE (Personal Income and
      Outlays), 8:30 AM ET. These land before the 9:30 AM open, so with the
      default 15 minutes they never block a regular-hours entry. They matter
      only if MACRO_BLACKOUT_MINUTES is raised to 60 or more, or for ad-hoc
      events added during market hours.
  10:00 AM ET releases (ISM, JOLTS, consumer confidence, ...) are not built in;
  add them with MACRO_BLACKOUT_EVENTS.
* Earnings blackout (per symbol): no new entries in a stock on its earnings
  date (ET calendar day). ETFs have no earnings and are skipped. Earnings dates
  come from EARNINGS_BLACKOUT_OVERRIDES first, then from the public
  stockanalysis.com quote page, fetched at most once per symbol per ET day in a
  background thread with a short timeout. A failed or slow lookup fails OPEN:
  the symbol trades normally and the trading loop never waits on the network.

Exits, stops, targets, trailing stops, and end-of-day flattening never call this
module. Every check is wrapped so a bug here can never block or crash trading:
on any internal error the entry is allowed and an error is logged once.
"""
import json
import re
import threading
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")

# ---- scheduled macro calendar ----------------------------------------------
# FOMC decision days (second day of each meeting), federalreserve.gov calendar,
# checked Dec 19, 2026. 2027 dates are tentative until confirmed by the Fed.
# The Oct 26-27, 2027 meeting is listed as a strategy meeting; it is kept here
# because a blackout only skips new entries for a short window.
FOMC_DECISIONS = (
    "2026-12-09",
    "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09",
    "2027-07-28", "2027-09-15", "2027-10-27", "2027-11-17",
)
# Minutes come out three weeks after the decision, 2:00 PM ET. Dec 30, 2026 is
# confirmed; the 2027 dates follow the three-week rule and can move.
FOMC_MINUTES = (
    "2026-12-30",
    "2027-02-17", "2027-04-07", "2027-05-19", "2027-06-30",
    "2027-08-18", "2027-10-06", "2027-11-17", "2027-12-08",
)
# BLS schedule of releases, checked Dec 19, 2026.
CPI_RELEASES = (
    "2026-12-10",
    "2027-01-13", "2027-02-11", "2027-03-10", "2027-04-13", "2027-05-12",
    "2027-06-10", "2027-07-14", "2027-08-11", "2027-09-14", "2027-10-14",
    "2027-11-10", "2027-12-10",
)
JOBS_RELEASES = (
    "2026-12-04",
    "2027-01-08", "2027-02-05", "2027-03-05", "2027-04-02", "2027-05-07",
    "2027-06-04", "2027-07-02", "2027-08-06", "2027-09-03", "2027-10-08",
    "2027-11-05", "2027-12-03",
)
# BEA release schedule (Personal Income and Outlays), checked Dec 19, 2026.
PCE_RELEASES = (
    "2026-12-23",
    "2027-01-28", "2027-02-25", "2027-03-31", "2027-04-29", "2027-05-27",
    "2027-06-25", "2027-07-29", "2027-08-25", "2027-09-30", "2027-10-28",
    "2027-11-24", "2027-12-22",
)

# Funds in or near the stock universe. They hold companies but never report
# their own earnings, so the earnings check skips them without a lookup.
ETFS = frozenset({
    "SPY", "QQQ", "IWM", "DIA", "SOXL", "TQQQ", "SQQQ", "SOXS", "VOO", "VTI",
    "XLK", "XLF", "XLE", "SMH", "ARKK", "TLT", "GLD", "SLV", "UVXY", "VXX",
})

_EARNINGS_RE = re.compile(r'earningsDate:"([A-Z][a-z]{2} \d{1,2}, \d{4})"')
_LABEL_RE = re.compile(r'earningsDateLabel:"([^"]*)"')
_MONTHS = {m: i for i, m in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}

_LOCK = threading.Lock()
_EARNINGS = {}      # symbol -> {"day": date, "date": date|None, "label": str, "error": str|None}
_PENDING = set()    # symbols with a lookup running
_WARNED = set()     # (symbol, day) already logged as failed
_GEN = [0]          # bumped by reset_cache so a stale lookup cannot refill the cache
_ERRORS_LOGGED = set()


def _log(kind, **data):
    try:
        from agent import log
        log(kind, **data)
    except Exception:
        pass


def _log_error_once(where, exc):
    key = (where, type(exc).__name__, str(exc)[:200])
    if key in _ERRORS_LOGGED:
        return
    _ERRORS_LOGGED.add(key)
    _log("error", error=f"event blackout {where} failed open: {exc}")


# ---- settings (read at call time so config changes and tests apply) ----------

def _enabled():
    return bool(getattr(config, "EVENT_BLACKOUT_ENABLED", True))


def _macro_minutes():
    try:
        return max(0, int(getattr(config, "MACRO_BLACKOUT_MINUTES", 15)))
    except (TypeError, ValueError):
        return 15


def _earnings_enabled():
    return bool(getattr(config, "EARNINGS_BLACKOUT_ENABLED", True))


def _lookup_enabled():
    return bool(getattr(config, "EARNINGS_LOOKUP_ENABLED", True))


# ---- time helpers ------------------------------------------------------------

def _now_utc(now=None):
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if now.tzinfo is None:
        # Engine clock strings are UTC ISO; a naive value is read as UTC.
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _et_at(day, hh, mm):
    d = date.fromisoformat(day) if isinstance(day, str) else day
    return datetime.combine(d, time(hh, mm), tzinfo=ET)


def _iso_utc(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _et_label(dt):
    return dt.astimezone(ET).strftime("%Y-%m-%d %H:%M ET")


# ---- macro events ------------------------------------------------------------

def _parse_custom_time(text):
    """Custom event time. Naive values are ET wall clock; offsets are honored."""
    text = str(text).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    if "T" not in text and " " in text:
        text = text.replace(" ", "T", 1)
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ET)
    return dt


def custom_events(raw=None):
    """Ad-hoc events from MACRO_BLACKOUT_EVENTS.

    Semicolon-separated items, each "LABEL@TIME" or just "TIME", or a JSON list
    of strings / {"label", "time"} / {"label", "start", "end"} objects. A naive
    time is ET. Bad items are skipped, never raised.
    """
    raw = getattr(config, "MACRO_BLACKOUT_EVENTS", "") if raw is None else raw
    raw = str(raw or "").strip()
    if not raw:
        return []
    if raw[0] in "[{":
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else [parsed]
        except ValueError:
            return []
    else:
        items = [p for p in raw.split(";") if p.strip()]
    out = []
    for item in items:
        try:
            if isinstance(item, dict):
                label = str(item.get("label") or "custom event")
                if item.get("start") and item.get("end"):
                    start, end = _parse_custom_time(item["start"]), _parse_custom_time(item["end"])
                    if end > start:
                        out.append({"label": label, "kind": "custom", "at": start,
                                    "start": start, "end": end})
                    continue
                at = _parse_custom_time(item.get("time"))
            else:
                text = str(item).strip()
                label, sep, when = text.rpartition("@")
                if not sep:
                    label, when = "custom event", text
                label = label.strip() or "custom event"
                at = _parse_custom_time(when)
            out.append({"label": label, "kind": "custom", "at": at})
        except Exception:
            continue
    return out


def macro_events():
    """Every scheduled macro event as {"label", "kind", "at", optional window}."""
    events = []
    for d in FOMC_DECISIONS:
        events.append({"label": "FOMC rate decision", "kind": "fomc", "at": _et_at(d, 14, 0)})
        # Press conference starts 30 minutes after the statement.
        events.append({"label": "FOMC press conference", "kind": "fomc_press", "at": _et_at(d, 14, 30)})
    for d in FOMC_MINUTES:
        events.append({"label": "FOMC minutes", "kind": "fomc_minutes", "at": _et_at(d, 14, 0)})
    for d in CPI_RELEASES:
        events.append({"label": "CPI", "kind": "cpi", "at": _et_at(d, 8, 30)})
    for d in JOBS_RELEASES:
        events.append({"label": "Jobs report (NFP)", "kind": "nfp", "at": _et_at(d, 8, 30)})
    for d in PCE_RELEASES:
        events.append({"label": "PCE", "kind": "pce", "at": _et_at(d, 8, 30)})
    events.extend(custom_events())
    events.sort(key=lambda e: e["at"])
    return events


def _window(event, minutes):
    if "start" in event and "end" in event:
        return event["start"], event["end"]
    start = event["at"] - timedelta(minutes=minutes)
    if event["kind"] == "fomc":
        # Runs through the press conference: 1:45 PM to 2:45 PM ET by default.
        end = event["at"] + timedelta(minutes=30 + minutes)
    else:
        end = event["at"] + timedelta(minutes=minutes)
    return start, end


def _window_view(event, start, end):
    return {
        "label": event["label"],
        "kind": event["kind"],
        "at_et": _et_label(event["at"]),
        "start": _iso_utc(start),
        "end": _iso_utc(end),
        "start_et": _et_label(start),
        "end_et": _et_label(end),
    }


def macro_status(now=None):
    """Active macro windows at now and the next upcoming event."""
    now = _now_utc(now)
    minutes = _macro_minutes()
    active, upcoming = [], None
    for event in macro_events():
        # The press conference is inside the decision window; report it once.
        if event["kind"] == "fomc_press":
            continue
        start, end = _window(event, minutes)
        if start <= now < end:
            active.append(_window_view(event, start, end))
        elif start > now and upcoming is None:
            upcoming = _window_view(event, start, end)
    return active, upcoming


# ---- earnings ----------------------------------------------------------------

def is_etf(symbol):
    return str(symbol or "").upper() in ETFS


def earnings_overrides(raw=None):
    """EARNINGS_BLACKOUT_OVERRIDES: "NVDA:2027-02-24,AAPL:2027-01-29".

    A symbol may list several dates separated by "|". Bad items are skipped.
    """
    raw = getattr(config, "EARNINGS_BLACKOUT_OVERRIDES", "") if raw is None else raw
    out = {}
    for item in str(raw or "").replace(";", ",").split(","):
        sym, sep, dates = item.partition(":")
        sym = sym.strip().upper()
        if not sep or not sym:
            continue
        for d in dates.split("|"):
            try:
                out.setdefault(sym, set()).add(date.fromisoformat(d.strip()))
            except ValueError:
                continue
    return out


def parse_earnings_page(html):
    """(date, label) from a stockanalysis.com quote page, or (None, "")."""
    m = _EARNINGS_RE.search(html or "")
    if not m:
        return None, ""
    mon, day, year = m.group(1).replace(",", "").split()
    label = _LABEL_RE.search(html or "")
    try:
        return date(int(year), _MONTHS[mon], int(day)), (label.group(1) if label else "")
    except (KeyError, ValueError):
        return None, ""


def fetch_earnings_date(symbol, timeout=None):
    """Public quote page lookup. Raises on network/HTTP errors."""
    import requests
    timeout = timeout or float(getattr(config, "EARNINGS_LOOKUP_TIMEOUT_SECONDS", 5) or 5)
    resp = requests.get(
        f"https://stockanalysis.com/stocks/{symbol.lower()}/",
        timeout=timeout,
        headers={"User-Agent": "Mozilla/5.0 (daytrader paper-trading earnings check)"},
    )
    resp.raise_for_status()
    return parse_earnings_page(resp.text)


def _start_lookup(symbols, day):
    """Fetch missing symbols in one daemon thread. Never blocks the caller."""
    with _LOCK:
        todo = [s for s in symbols if s not in _PENDING
                and (_EARNINGS.get(s) or {}).get("day") != day]
        _PENDING.update(todo)
    if not todo:
        return None

    gen = _GEN[0]
    # Bind the fetcher now: the lookup belongs to the moment it was started.
    fetcher = fetch_earnings_date

    def run():
        from concurrent.futures import ThreadPoolExecutor
        timeout = float(getattr(config, "EARNINGS_LOOKUP_TIMEOUT_SECONDS", 5) or 5)

        def one(sym):
            try:
                d, label = fetcher(sym, timeout)
                row = {"day": day, "date": d, "label": label, "error": None}
            except Exception as e:  # fail open: no date means no earnings block
                row = {"day": day, "date": None, "label": "", "error": str(e)[:200]}
            with _LOCK:
                if gen != _GEN[0]:
                    return  # cache was reset while this lookup ran
                _EARNINGS[sym] = row
                _PENDING.discard(sym)
            if row["error"] and (sym, day) not in _WARNED:
                _WARNED.add((sym, day))
                _log("event_blackout", symbol=sym,
                     detail=f"earnings lookup failed, trading {sym} normally today: {row['error']}")

        try:
            with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
                list(pool.map(one, todo))
        finally:
            with _LOCK:
                # A lookup started before reset_cache must not clear symbols that a
                # newer lookup (after the reset) has marked pending.
                if gen == _GEN[0]:
                    _PENDING.difference_update(todo)

    thread = threading.Thread(target=run, name="earnings-lookup", daemon=True)
    thread.start()
    return thread


def _stock_symbols(symbols=None):
    symbols = config.WATCHLIST if symbols is None else symbols
    return [str(s).upper() for s in symbols if not is_etf(s) and "/" not in str(s)]


def earnings_dates(symbols, day, fetch=True):
    """{symbol: {"dates", "source", "label"}} for day. Starts background lookups
    for symbols not yet checked today; never waits for them."""
    overrides = earnings_overrides()
    out, missing = {}, []
    for sym in symbols:
        if sym in overrides:
            out[sym] = {"dates": set(overrides[sym]), "source": "override", "label": "override"}
            continue
        with _LOCK:
            row = _EARNINGS.get(sym)
        if row and row["day"] == day:
            out[sym] = {"dates": {row["date"]} if row["date"] else set(),
                        "source": "lookup_failed" if row["error"] else "stockanalysis",
                        "label": row["label"]}
        else:
            missing.append(sym)
            out[sym] = {"dates": set(), "source": "pending" if _lookup_enabled() else "lookup_off",
                        "label": ""}
    if missing and fetch and _lookup_enabled():
        _start_lookup(missing, day)
    return out


def _earnings_blocked(day, info):
    dates = info.get("dates") or set()
    if day in dates:
        return True
    if getattr(config, "EARNINGS_BLACKOUT_NEXT_DAY", False):
        # Day after a report: catches the gap after an after-close release.
        prev = day - timedelta(days=1)
        while prev.weekday() >= 5:
            prev -= timedelta(days=1)
        if prev in dates:
            return True
    return False


def warm_earnings_cache(now=None):
    """Start today's earnings lookups for the watchlist in the background."""
    try:
        if not (_enabled() and _earnings_enabled() and _lookup_enabled()):
            return
        day = _now_utc(now).astimezone(ET).date()
        earnings_dates(_stock_symbols(), day)
    except Exception as e:
        _log_error_once("earnings warm-up", e)


# ---- public checks -----------------------------------------------------------

def stock_entry_block(symbol, now=None):
    """None if a new stock entry is allowed, else "macro_blackout:<event>" or
    "earnings_blackout:<symbol>". Fails open on any internal error."""
    try:
        if not _enabled():
            return None
        now = _now_utc(now)
        active, _upcoming = macro_status(now)
        if active:
            labels = " + ".join(dict.fromkeys(a["label"] for a in active))
            return f"macro_blackout:{labels}"
        sym = str(symbol or "").upper()
        if not _earnings_enabled() or is_etf(sym):
            return None
        day = now.astimezone(ET).date()
        info = earnings_dates([sym], day).get(sym) or {}
        if _earnings_blocked(day, info):
            return f"earnings_blackout:{sym}"
        return None
    except Exception as e:
        _log_error_once("entry check", e)
        return None


def status(now=None, symbols=None):
    """Dashboard view for /api/state. Never raises, never waits on the network."""
    try:
        now = _now_utc(now)
        day = now.astimezone(ET).date()
        active, upcoming = macro_status(now)
        watch = list(config.WATCHLIST if symbols is None else symbols)
        syms = _stock_symbols(watch)
        enabled = _enabled()
        earn_on = enabled and _earnings_enabled()
        found = earnings_dates(syms, day, fetch=earn_on) if earn_on else {}
        blocked = sorted(s for s, info in found.items() if _earnings_blocked(day, info))
        return {
            "enabled": enabled,
            "macro": {
                "minutes": _macro_minutes(),
                "active": bool(active) and enabled,
                "active_windows": active if enabled else [],
                "next_event": upcoming,
            },
            "earnings": {
                "enabled": earn_on,
                "date": day.isoformat(),
                "blocked_today": blocked,
                "dates": {s: {"date": min(i["dates"]).isoformat() if i["dates"] else None,
                              "source": i["source"]} for s, i in sorted(found.items())},
                "skipped_etfs": sorted(str(s).upper() for s in watch if is_etf(s)),
            },
        }
    except Exception as e:
        return {"enabled": None, "error": str(e)[:200]}


def reset_cache():
    """Test helper."""
    with _LOCK:
        _EARNINGS.clear()
        _PENDING.clear()
        _WARNED.clear()
        _GEN[0] += 1
