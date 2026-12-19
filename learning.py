"""Learning loop: the bot studies its own closed trades and adapts.

What it can change:
* what gets traded (a clearly losing setup or setup x symbol is paused, then
  re-tested with one small probe trade after a cooldown),
* how candidates are ranked (setups that have been working go first),
* size, but only downward (a weak combo trades smaller; nothing ever trades
  above the size the risk code already allows),
* a handful of non-risk entry-filter knobs, and only when the nightly review
  shows the change beats the current setting out of sample.

What it can never change: position caps, per-trade risk, daily loss limits,
stops and targets, halts, the profit vaults, LIVE_TRADING or paper mode. The
multiplier it hands to sizing is clamped to [0, 1] and the param overlay is a
whitelist that contains no risk key (tests prove both).

Every public entry point swallows its own errors and falls back to the old
static behaviour, so a learning bug can never stop the bot from trading.
"""
import json
import math
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import config

ET = ZoneInfo("America/New_York")


def _flag(name, default=True):
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() not in ("0", "false", "off", "no")


def _float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


ENABLED = _flag("LEARNING_ENABLED", True)
TUNING_ENABLED = _flag("LEARNING_TUNING", True)
HALF_LIFE_DAYS = _float("LEARN_HALF_LIFE_DAYS", 7)
MIN_TRADES = int(_float("LEARN_MIN_TRADES", 8))       # sample before a pause
WEAK_MIN_TRADES = int(_float("LEARN_WEAK_MIN_TRADES", 4))  # sample before a size cut
COOLDOWN_HOURS = _float("LEARN_COOLDOWN_HOURS", 48)
PROBE_FACTOR = 0.25
WEAK_FACTOR = 0.5
LOOKBACK_DAYS = int(_float("LEARN_LOOKBACK_DAYS", 30))
MERGE_SECONDS = 120          # partial fills of one exit become one trade
LESSONS_MAX = 30
LESSON_BATCH = 5
LESSON_MIN_GAP_SECONDS = 600
SNAPSHOT_TTL_SECONDS = 60
REVIEW_TIME_ET = (16, 20)    # after the 16:00 close and the 15:50 flatten
REVIEW_MIN_TRADES = 8
REVIEW_DAYS = {"stocks": 3, "crypto": 14}
REVIEW_BUDGET_SECONDS = 420  # per book; a 3-day stock replay is roughly 30-60 s
REVIEW_EQUITY = 50_000

BOOKS = ("stocks", "crypto")

# Non-risk entry filters the nightly review may nudge, one step at a time.
# (step, lower bound, upper bound, integer?). min_rvol may only tighten:
# its floor is the configured value, so the review never loosens the chosen
# volume filter. Nothing here is a stop, target, size, or limit.
TUNABLES = {
    "crypto": {
        "momentum_bars": (2, 4, 16, True),
        "rolling_range_bars": (5, 10, 40, True),
        "ema_slope_bars": (1, 2, 6, True),
        "min_rvol": (0.25, None, 1.5, False),
    },
    "stocks": {
        "momentum_bars": (2, 3, 15, True),
        "rolling_range_bars": (10, 20, 90, True),
        "gap_min_pct": (0.1, 0.1, 0.6, False),
        "extension_full": (0.25, 0.75, 2.5, False),
        "min_rvol": (0.2, None, 1.2, False),
    },
}

# Keys that must never appear in TUNABLES (checked by the tests).
RISK_KEYS = frozenset({
    "min_stop_pct", "max_stop_pct", "atr_mult", "atr_period", "min_reward_risk",
    "target_r", "min_target_pct", "taker_fee_pct", "spread_buffer_pct",
    "max_spread_pct", "require_trend", "near_size", "allow_near",
    "max_position_pct", "max_open_positions", "max_gross_exposure_pct",
    "max_trades_per_day", "daily_loss_limit_pct", "fallback_size_factor",
})

_TIER = {"strong": 0, "ok": 1, "learning": 1, "weak": 2, "probe": 3, "disabled": 4}

_lock = threading.RLock()
_cache = {"at": 0.0, "sig": None, "snap": None, "block": None, "block_sig": None}
_lesson_state = {"running": False, "last": 0.0}


# ---- files -------------------------------------------------------------
def _data_dir():
    return os.path.dirname(config.SETUP_PNL_FILE or "") or "."


def lessons_path():
    return os.getenv("LESSONS_FILE") or os.path.join(_data_dir(), "lessons.json")


def state_path():
    return os.getenv("LEARNING_FILE") or os.path.join(_data_dir(), "learning.json")


def _read_json(path, default):
    try:
        with open(path) as handle:
            data = json.load(handle)
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _write_json(path, payload):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump(payload, handle, default=str)
    os.replace(tmp, path)


def load_state():
    data = _read_json(state_path(), {})
    data.setdefault("tuned", {"stocks": {}, "crypto": {}})
    data.setdefault("reviews", [])
    return data


def save_state(data):
    _write_json(state_path(), data)


# ---- trades ------------------------------------------------------------
def _parse_ts(value):
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _book_of(asset_class):
    return "crypto" if str(asset_class or "").lower() == "crypto" else "stocks"


def _pos_num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _notional(qty, price):
    q, p = _pos_num(qty), _pos_num(price)
    return abs(q * p) if q and p else None


def from_ledger(trades):
    out = []
    for t in trades or []:
        ts = _parse_ts(t.get("closed_at") or t.get("exit_time"))
        try:
            pnl = float(t.get("pnl") or 0)
        except (TypeError, ValueError):
            continue
        if ts is None:
            continue
        out.append({"book": _book_of(t.get("asset_class")), "setup": t.get("setup") or "unknown",
                    "symbol": str(t.get("symbol") or "").upper(), "pnl": pnl, "ts": ts,
                    "side": t.get("side") or "long", "exit_reason": t.get("exit_reason"),
                    "notional": _notional(t.get("qty"), t.get("entry")), "equity": None})
    return out


def from_markers(markers, book):
    """Exit fills from the books' equity markers, partial fills merged."""
    exits = []
    for m in markers or []:
        if m.get("kind") not in (None, "exit") or m.get("pnl") is None:
            continue
        ts = _parse_ts(m.get("ts"))
        if ts is None:
            continue
        try:
            pnl = float(m["pnl"])
        except (TypeError, ValueError):
            continue
        exits.append({"book": book, "setup": m.get("setup") or "unknown",
                      "symbol": str(m.get("symbol") or "").upper(), "pnl": pnl, "ts": ts,
                      "side": m.get("side"), "exit_reason": m.get("reason"),
                      "notional": _notional(m.get("qty"), m.get("price")),
                      "equity": _pos_num(m.get("equity"))})
    exits.sort(key=lambda t: t["ts"])
    merged = []
    for t in exits:
        last = merged[-1] if merged else None
        if (last and last["symbol"] == t["symbol"] and last["setup"] == t["setup"]
                and (t["ts"] - last["ts"]).total_seconds() <= MERGE_SECONDS):
            last["pnl"] += t["pnl"]
            last["ts"] = t["ts"]
            if last.get("notional") is None or t.get("notional") is None:
                last["notional"] = None
            else:
                last["notional"] += t["notional"]
            last["equity"] = t.get("equity") or last.get("equity")
        else:
            merged.append(dict(t))
    return merged


def _ledger_trades():
    try:
        from setup_pnl import get_ledger
        ledger = get_ledger()
        with ledger._lock:
            return list(ledger.trades)
    except Exception:
        return []


def _book_markers():
    out = {}
    try:
        import virtual_books
        if not virtual_books.enabled():
            return out
        books = virtual_books.get_books()
        for name in BOOKS:
            try:
                out[name] = list((books.chart(name) or {}).get("markers") or [])
            except Exception:
                out[name] = []
    except Exception:
        return {}
    return out


def collect_trades(ledger_trades=None, markers=None, now=None):
    """Closed trades per book. Each book uses whichever source saw more trades.

    The setup ledger keeps R and exit reasons but has been reset with the
    account; the books' fill markers come straight from Alpaca fills. Picking
    one source per book avoids counting a trade twice.
    """
    ledger = from_ledger(_ledger_trades() if ledger_trades is None else ledger_trades)
    markers = _book_markers() if markers is None else markers
    now = now or datetime.now(timezone.utc)
    floor = now - timedelta(days=LOOKBACK_DAYS)
    out = {}
    for book in BOOKS:
        a = [t for t in ledger if t["book"] == book]
        b = from_markers(markers.get(book) or [], book)
        chosen = b if len(b) > len(a) else a
        out[book] = sorted((t for t in chosen if t["ts"] >= floor), key=lambda t: t["ts"])
    return out


# ---- stats -------------------------------------------------------------
def _weight(ts, now):
    age = max((now - ts).total_seconds() / 86400.0, 0.0)
    if HALF_LIFE_DAYS <= 0:
        return 1.0
    return 0.5 ** (age / HALF_LIFE_DAYS)


def stats(trades, now=None):
    now = now or datetime.now(timezone.utc)
    items = sorted(trades or [], key=lambda t: t["ts"])
    n = len(items)
    if not n:
        return {"trades": 0, "wins": 0, "win_rate": 0.0, "net_pnl": 0.0, "expectancy": 0.0,
                "w_expectancy": 0.0, "w_win_rate": 0.0, "profit_factor": None, "streak": 0,
                "last_pnl": None, "last_ts": None}
    pnls = [float(t["pnl"]) for t in items]
    wins = [p for p in pnls if p > 0]
    gross_win = sum(wins)
    gross_loss = -sum(p for p in pnls if p <= 0)
    weights = [_weight(t["ts"], now) for t in items]
    wsum = sum(weights) or 1.0
    streak = 0
    for p in reversed(pnls):
        if p > 0 and streak >= 0:
            streak += 1
        elif p <= 0 and streak <= 0:
            streak -= 1
        else:
            break
    return {
        "trades": n,
        "wins": len(wins),
        "win_rate": len(wins) / n * 100,
        "net_pnl": sum(pnls),
        "expectancy": sum(pnls) / n,
        "w_expectancy": sum(w * p for w, p in zip(weights, pnls)) / wsum,
        "w_win_rate": sum(w for w, p in zip(weights, pnls) if p > 0) / wsum * 100,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "streak": streak,
        "last_pnl": pnls[-1],
        "last_ts": items[-1]["ts"].isoformat(),
    }


def _hour_bucket(ts):
    local = ts.astimezone(ET)
    return f"{local.hour:02d}:00 ET"


def group(trades, key, now=None):
    buckets = {}
    for t in trades:
        buckets.setdefault(key(t), []).append(t)
    rows = []
    for k, items in buckets.items():
        rows.append({"key": k, **stats(items, now)})
    rows.sort(key=lambda r: (-r["w_expectancy"], -r["trades"], str(r["key"])))
    return rows


def _money(v):
    v = float(v or 0)
    return ("-" if v < 0 else "+") + "$" + f"{abs(v):,.0f}"


def verdict(s, now=None):
    """(status, size multiplier, reason) for one stats row. Multiplier is in [0, 1]."""
    now = now or datetime.now(timezone.utc)
    if not s or s["trades"] < WEAK_MIN_TRADES:
        return "learning", 1.0, "not enough trades yet"
    n, exp, wexp = s["trades"], s["expectancy"], s["w_expectancy"]
    pf = s["profit_factor"]
    why = f"{n} trades, {s['win_rate']:.0f}% win, {_money(wexp)}/trade"
    if exp >= 0 or wexp >= 0:
        if n >= MIN_TRADES and wexp > 0 and (pf is None or pf >= 1.5):
            return "strong", 1.0, why
        return "ok", 1.0, why
    clearly = n >= MIN_TRADES and ((pf is not None and pf < 0.75) or s["win_rate"] < 35)
    if not clearly:
        return "weak", WEAK_FACTOR, why
    if s["last_pnl"] is not None and s["last_pnl"] > 0:
        # The last probe (or trade) won: back on, at reduced size.
        return "weak", WEAK_FACTOR, why + "; last trade won, re-enabled small"
    last = _parse_ts(s["last_ts"])
    hours = (now - last).total_seconds() / 3600 if last else COOLDOWN_HOURS
    if hours < COOLDOWN_HOURS:
        return "disabled", 0.0, why + f"; paused, probe in {COOLDOWN_HOURS - hours:.0f}h"
    return "probe", PROBE_FACTOR, why + "; cooldown over, one small probe allowed"


def clamp_factor(value):
    """Learning may only shrink size. Anything above 1 or below 0 is clipped."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 1.0
    if value != value:  # NaN
        return 1.0
    return max(0.0, min(1.0, value))


def gate_from(trades, setup, symbol, now=None):
    """Combined verdict for a setup x symbol: worst of the setup and the combo."""
    now = now or datetime.now(timezone.utc)
    symbol = str(symbol or "").upper()
    by_setup = [t for t in trades if t["setup"] == setup]
    combo = [t for t in by_setup if t["symbol"] == symbol]
    s_status, s_factor, s_why = verdict(stats(by_setup, now), now)
    c_status, c_factor, c_why = verdict(stats(combo, now), now)
    if c_status != "learning" and _TIER[c_status] >= _TIER[s_status]:
        status, why, scope = c_status, c_why, f"{setup} on {symbol}"
    else:
        status, why, scope = s_status, s_why, f"{setup} (all symbols)"
    factor = clamp_factor(min(s_factor, c_factor))
    if status == "disabled":
        factor = 0.0
    return {"setup": setup, "symbol": symbol, "status": status, "factor": factor,
            "scope": scope, "reason": why}


# ---- snapshot ------------------------------------------------------------
def _signature(trades):
    return tuple((b, len(trades[b]), trades[b][-1]["ts"].isoformat() if trades[b] else "")
                 for b in BOOKS)


def _rows(rows):
    return [{**r, "key": "/".join(r["key"]) if isinstance(r["key"], tuple) else r["key"]}
            for r in rows]


def build_snapshot(trades, now=None):
    now = now or datetime.now(timezone.utc)
    books = {}
    gates = {}
    for book in BOOKS:
        items = trades.get(book) or []
        seen_scopes = set()
        book_gates = []
        for row in group(items, lambda t: (t["setup"], t["symbol"]), now):
            setup, symbol = row["key"]
            g = gate_from(items, setup, symbol, now)
            if g["status"] in ("disabled", "probe", "weak") and g["scope"] not in seen_scopes:
                seen_scopes.add(g["scope"])
                book_gates.append(g)
        book_gates.sort(key=lambda g: (-_TIER[g["status"]], g["scope"]))
        gates[book] = book_gates
        books[book] = {
            "overall": stats(items, now),
            "by_setup": _rows(group(items, lambda t: t["setup"], now)),
            "by_symbol": _rows(group(items, lambda t: t["symbol"], now)),
            "by_hour": _rows(group(items, lambda t: _hour_bucket(t["ts"]), now)),
        }
    return {"generated_at": now.isoformat(timespec="seconds"), "books": books, "gates": gates,
            "trades": trades}


def snapshot(now=None, force=False):
    """Cached learning snapshot. Rebuilt when trades change or after the TTL."""
    with _lock:
        stamp = time.monotonic()
        if (not force and _cache["snap"] is not None
                and stamp - _cache["at"] < SNAPSHOT_TTL_SECONDS):
            return _cache["snap"]
        trades = collect_trades(now=now)
        sig = _signature(trades)
        if not force and _cache["snap"] is not None and sig == _cache["sig"]:
            _cache["at"] = stamp
            return _cache["snap"]
        snap = build_snapshot(trades, now)
        _cache.update(at=stamp, sig=sig, snap=snap)
        return snap


def reset_cache():
    with _lock:
        _cache.update(at=0.0, sig=None, snap=None, block=None, block_sig=None)
        _param_cache.update(at=0.0, tuned=None)


def gate(book, setup, symbol, now=None):
    """Live gate for one candidate. Any failure means 'ok, full size' (old behaviour)."""
    neutral = {"setup": setup, "symbol": str(symbol or "").upper(), "status": "ok",
               "factor": 1.0, "scope": setup, "reason": "learning off"}
    if not ENABLED:
        return neutral
    try:
        snap = snapshot()
        return gate_from(snap["trades"].get(book) or [], setup, symbol, now)
    except Exception:
        return neutral


def rank(signals, book, now=None):
    """Stable re-sort: working setups first, weak ones later, score order within a tier."""
    if not ENABLED:
        return list(signals)
    try:
        decorated = []
        for i, sig in enumerate(signals):
            g = gate(book, sig.get("setup"), sig.get("symbol"), now)
            decorated.append((_TIER.get(g["status"], 1), i, sig))
        decorated.sort(key=lambda x: (x[0], x[1]))
        return [d[2] for d in decorated]
    except Exception:
        return list(signals)


# ---- prompt block for the stock agent -------------------------------------
def _fmt_row(r):
    return f"{r['key']} {r['trades']}t {r['win_rate']:.0f}%w {_money(r['w_expectancy'])}/t"


def prompt_block(book="stocks"):
    """A few compact lines about the agent's own track record. Cached per trade set."""
    if not ENABLED:
        return ""
    try:
        snap = snapshot()
        lessons = recent_lessons(book, 4)
        sig = (snap["generated_at"], tuple(l["text"] for l in lessons))
        with _lock:
            if _cache["block_sig"] == sig and _cache["block"] is not None:
                return _cache["block"]
        data = snap["books"][book]
        overall = data["overall"]
        text = ""
        if overall["trades"]:
            setups = [r for r in data["by_setup"] if r["trades"] >= 2]
            symbols = [r for r in data["by_symbol"] if r["trades"] >= 2]
            lines = [f"Your track record ({book}, last {LOOKBACK_DAYS}d, recent trades weigh more): "
                     f"{overall['trades']} trades, {overall['win_rate']:.0f}% win, "
                     f"{_money(overall['w_expectancy'])}/trade."]
            if setups:
                best = [r for r in setups[:3] if r["w_expectancy"] > 0]
                if best:
                    lines.append("Best setups: " + "; ".join(_fmt_row(r) for r in best))
                worst = [r for r in setups[::-1][:3] if r["w_expectancy"] < 0]
                if worst:
                    lines.append("Worst setups: " + "; ".join(_fmt_row(r) for r in worst))
            if symbols:
                best = [r for r in symbols[:3] if r["w_expectancy"] > 0]
                if best:
                    lines.append("Best symbols: " + "; ".join(_fmt_row(r) for r in best))
                worst = [r for r in symbols[::-1][:3] if r["w_expectancy"] < 0]
                if worst:
                    lines.append("Worst symbols: " + "; ".join(_fmt_row(r) for r in worst))
            paused = [g for g in snap["gates"].get(book, []) if g["status"] == "disabled"][:4]
            if paused:
                lines.append("Clearly losing, skip unless nothing else qualifies: "
                             + "; ".join(g["scope"] for g in paused))
            if lessons:
                lines.append("Lessons from your closed trades:")
                lines.extend(f"- {l['text']}" for l in lessons)
            lines.append("When signals are close, prefer the setups and symbols that have been working.")
            text = "\n".join(lines)
        with _lock:
            _cache.update(block=text, block_sig=sig)
        return text
    except Exception:
        return ""


# ---- lessons --------------------------------------------------------------
def _trade_key(t):
    return f"{t['book']}|{t['symbol']}|{t['setup']}|{t['ts'].isoformat()}"


def _norm_words(text):
    return set(re.findall(r"[a-z0-9]+", str(text).lower()))


def is_duplicate(text, existing):
    words = _norm_words(text)
    if not words:
        return True
    for other in existing:
        o = _norm_words(other)
        if o and (words == o or len(words & o) / len(words | o) >= 0.7):
            return True
    return False


def load_lessons():
    data = _read_json(lessons_path(), {})
    data.setdefault("seen", [])
    data.setdefault("lessons", [])
    return data


def recent_lessons(book=None, limit=5):
    try:
        items = load_lessons()["lessons"]
    except Exception:
        return []
    if book:
        items = [l for l in items if l.get("book") == book]
    return items[-limit:][::-1]


def add_lessons(data, entries):
    """Dedupe against what is stored, cap the file, newest last. Returns how many were added."""
    added = 0
    for entry in entries:
        text = " ".join(str(entry.get("text") or "").split())[:160]
        if not text or is_duplicate(text, [l["text"] for l in data["lessons"]]):
            continue
        data["lessons"].append({**entry, "text": text})
        added += 1
    data["lessons"] = data["lessons"][-LESSONS_MAX:]
    return added


def pending_trades(data, trades):
    seen = set(data.get("seen") or [])
    out = []
    for book in BOOKS:
        out.extend(t for t in trades.get(book) or [] if _trade_key(t) not in seen)
    out.sort(key=lambda t: t["ts"])
    return out


def _lesson_prompt(batch):
    rows = []
    for i, t in enumerate(batch, 1):
        local = t["ts"].astimezone(ET).strftime("%a %H:%M ET")
        rows.append(f"{i}. {t['book']} {t['symbol']} {t['setup']} {t.get('side') or ''} "
                    f"closed {local}, P&L {_money(t['pnl'])}, exit: {t.get('exit_reason') or 'n/a'}")
    return ("You review closed paper day trades. For each numbered trade write ONE lesson of at most "
            "15 words that would improve future entries or setup choice. Never suggest bigger size, "
            "wider stops, or skipping risk rules. Reply with exactly one line per trade, formatted "
            "'<number>. <lesson>'.\n\n" + "\n".join(rows))


def parse_lessons(text, batch):
    out = []
    for line in str(text or "").splitlines():
        m = re.match(r"\s*(\d+)[\.\)]\s*(.+)", line)
        if not m:
            continue
        idx = int(m.group(1)) - 1
        if 0 <= idx < len(batch):
            t = batch[idx]
            out.append({"text": m.group(2).strip(), "book": t["book"], "setup": t["setup"],
                        "symbol": t["symbol"], "pnl": round(t["pnl"], 2),
                        "ts": t["ts"].isoformat(timespec="seconds")})
    return out


def distill_lessons(client, model=None, trades=None, now=None):
    """Ask the model for one line per new closed trade (batched). Returns lessons added."""
    path = lessons_path()
    first_run = not os.path.exists(path)
    data = load_lessons()
    trades = trades if trades is not None else collect_trades(now=now)
    pending = pending_trades(data, trades)
    if first_run and len(pending) > LESSON_BATCH:
        # Start from the most recent trades instead of a huge backlog.
        data["seen"].extend(_trade_key(t) for t in pending[:-LESSON_BATCH])
        pending = pending[-LESSON_BATCH:]
    if not pending:
        if first_run:
            _write_json(path, data)
        return 0
    batch = pending[:LESSON_BATCH]
    resp = client.messages.create(model=model or config.MODEL, max_tokens=400,
                                  system="You are a terse trading coach.", tools=[],
                                  messages=[{"role": "user", "content": _lesson_prompt(batch)}])
    text = "\n".join(getattr(b, "text", "") or "" for b in (resp.content or [])
                     if getattr(b, "type", "") == "text")
    added = add_lessons(data, parse_lessons(text, batch))
    data["seen"].extend(_trade_key(t) for t in batch)
    data["seen"] = data["seen"][-2000:]
    _write_json(path, data)
    with _lock:
        _cache.update(block=None, block_sig=None)
    _log("learning_lessons", added=added, reviewed=len(batch))
    return added


def maybe_distill_async(client, model=None):
    """Kick off lesson distillation in the background, at most every 10 minutes."""
    if not ENABLED or client is None:
        return False
    with _lock:
        if _lesson_state["running"]:
            return False
        if _lesson_state["last"] and time.monotonic() - _lesson_state["last"] < LESSON_MIN_GAP_SECONDS:
            return False
        _lesson_state.update(running=True, last=time.monotonic())

    def work():
        try:
            distill_lessons(client, model)
        except Exception as exc:
            _log("learning_error", error=f"lessons: {exc}")
        finally:
            with _lock:
                _lesson_state["running"] = False

    threading.Thread(target=work, name="lessons", daemon=True).start()
    return True


# ---- tuned entry filters -------------------------------------------------
def _bounds(mode, key, base_value):
    step, lo, hi, integer = TUNABLES[mode][key]
    if lo is None:
        lo = base_value  # tighten only
    return step, lo, hi, integer


def apply_tuning(mode, base, tuned=None):
    """Base params with accepted tweaks overlaid. Only TUNABLES keys, always clamped."""
    out = dict(base)
    if not (ENABLED and TUNING_ENABLED):
        return out
    if tuned is None:
        try:
            tuned = (load_state().get("tuned") or {}).get(mode) or {}
        except Exception:
            tuned = {}
    for key, value in (tuned or {}).items():
        if key not in TUNABLES.get(mode, {}) or key in RISK_KEYS or key not in base:
            continue
        try:
            step, lo, hi, integer = _bounds(mode, key, float(base[key]))
            value = max(float(lo), min(float(hi), float(value)))
        except (TypeError, ValueError):
            continue
        out[key] = int(round(value)) if integer else round(value, 4)
    return out


_param_cache = {"at": 0.0, "tuned": None}


def _tuned(mode):
    stamp = time.monotonic()
    if _param_cache["tuned"] is None or stamp - _param_cache["at"] > 60:
        try:
            _param_cache["tuned"] = load_state().get("tuned") or {}
        except Exception:
            _param_cache["tuned"] = {}
        _param_cache["at"] = stamp
    return (_param_cache["tuned"] or {}).get(mode) or {}


def stock_signal_params():
    base = dict(config.SIGNALS)
    try:
        return apply_tuning("stocks", base, _tuned("stocks"))
    except Exception:
        return base


def crypto_signal_params():
    base = config.crypto_signal_params()
    try:
        return apply_tuning("crypto", base, _tuned("crypto"))
    except Exception:
        return base


def neighbors(mode, params, base):
    out = []
    for key in TUNABLES[mode]:
        if key not in params or key not in base:
            continue
        step, lo, hi, integer = _bounds(mode, key, float(base[key]))
        current = float(params[key])
        for direction in (-1, 1):
            value = current + direction * step
            value = int(round(value)) if integer else round(value, 4)
            if value < lo - 1e-9 or value > hi + 1e-9 or abs(value - current) < 1e-9:
                continue
            out.append((key, value))
    return out


def _split_score(trades, split):
    before, after = [], []
    for t in trades:
        ts = _parse_ts(t.get("exit_time"))
        if ts is None:
            continue
        (before if ts < split else after).append(float(t.get("pnl") or 0))
    return sum(before), len(before), sum(after), len(after)


def _et_date(ts):
    return ts.astimezone(ET).date().isoformat()


def used_oos_dates(state, mode):
    """Dates (ET, YYYY-MM-DD) this mode already scored as out of sample. Empty for fresh state."""
    raw = ((state or {}).get("used_oos_dates") or {})
    if not isinstance(raw, dict):
        return []
    dates = raw.get(mode) or []
    return sorted({str(d) for d in dates if d}) if isinstance(dates, (list, tuple, set)) else []


def review_mode(mode, bars, base, current, run=None, budget=REVIEW_BUDGET_SECONDS, offset=0,
                used_oos=None):
    """Try one-step tweaks. Accept the best in-sample one only if it also wins out of sample.

    used_oos lists dates already consumed as out of sample by earlier reviews.
    Trades that exit on those dates are left out of the out-of-sample score, so a
    date confirms a tweak at most once. The result lists the fresh out-of-sample
    dates it scored in 'oos_dates'.

    The first 70% of the window picks the candidate, the last 30% must confirm
    it by a clear margin over a minimum number of trades. Returns a result dict
    whose 'accepted' is {key: value} or None.
    """
    from backtest import Backtester, normalize_bars
    bars = normalize_bars(bars)
    stamps = [r["t"] for rows in bars.values() for r in rows]
    if not stamps:
        return {"mode": mode, "accepted": None, "why": "no bars"}
    start, end = min(stamps), max(stamps)
    split = start + (end - start) * 0.7

    def default_run(params):
        kwargs = {"stock_params": params} if mode == "stocks" else {"crypto_params": params}
        return Backtester(bars=bars, mode=mode, equity=REVIEW_EQUITY, **kwargs).run()["trades"]

    run = run or default_run
    t0 = time.monotonic()
    used = {str(d) for d in (used_oos or [])}
    oos_dates = sorted({_et_date(t) for t in stamps if t >= split} - used)
    fresh = set(oos_dates)

    def score(trades):
        s_in, c_in, s_out, c_out = _split_score(trades, split)
        if not used:
            return s_in, c_in, s_out, c_out
        kept = []
        for t in trades:
            ts = _parse_ts(t.get("exit_time"))
            if ts is not None and ts >= split and _et_date(ts) in used:
                continue
            kept.append(t)
        s_in, c_in, s_out, c_out = _split_score(kept, split)
        return s_in, c_in, s_out, c_out

    base_in, n_in, base_out, n_out = score(run(current))
    tried = []
    best = None
    candidates = neighbors(mode, current, base)
    if candidates:
        # Rotate the starting knob each night so a tight budget still covers them all.
        shift = offset % len(candidates)
        candidates = candidates[shift:] + candidates[:shift]
    for key, value in candidates:
        if time.monotonic() - t0 > budget:
            break
        params = dict(current)
        params[key] = value
        s_in, c_in, s_out, c_out = score(run(params))
        tried.append({"key": key, "value": value, "in": round(s_in, 2), "out": round(s_out, 2),
                      "trades_in": c_in, "trades_out": c_out})
        if c_in >= REVIEW_MIN_TRADES and s_in > base_in and (best is None or s_in > best["in"]):
            best = tried[-1]
    result = {"mode": mode, "baseline": {"in": round(base_in, 2), "out": round(base_out, 2),
                                          "trades_in": n_in, "trades_out": n_out},
              "tried": len(tried), "accepted": None, "candidate": best,
              "split": split.isoformat(timespec="minutes"),
              "oos_dates": oos_dates, "excluded_oos_dates": sorted(used & {_et_date(t) for t in stamps if t >= split}),
              "seconds": round(time.monotonic() - t0, 1)}
    if not fresh:
        result["why"] = "every out-of-sample date in this window was already used by an earlier review"
        return result
    if best is None:
        result["why"] = "no tweak beat the current settings in sample"
        return result
    margin = max(25.0, 0.10 * abs(base_out))
    if best["trades_out"] < REVIEW_MIN_TRADES:
        result["why"] = f"only {best['trades_out']} out-of-sample trades (need {REVIEW_MIN_TRADES})"
    elif best["out"] - base_out < margin:
        result["why"] = (f"{best['key']} {best['value']}: out of sample {_money(best['out'])} vs "
                         f"current {_money(base_out)}, needs {_money(margin)} better")
    else:
        result["accepted"] = {best["key"]: best["value"]}
        result["why"] = (f"{best['key']} {current.get(best['key'])} -> {best['value']}: out of sample "
                         f"{_money(best['out'])} vs {_money(base_out)}")
    return result


def run_review(now=None, fetcher=None, runner=None):
    """Nightly review for both books. Persists accepted tweaks and logs every outcome."""
    from backtest import fetch_history
    now = now or datetime.now(timezone.utc)
    state = load_state()
    results = []
    used_by_mode = state.get("used_oos_dates")
    if not isinstance(used_by_mode, dict):
        used_by_mode = {}
    state["used_oos_dates"] = used_by_mode
    for mode in ("crypto", "stocks"):
        base = config.crypto_signal_params() if mode == "crypto" else dict(config.SIGNALS)
        current = apply_tuning(mode, base, (state["tuned"] or {}).get(mode) or {})
        try:
            symbols = (list(config.CRYPTO_WATCHLIST) if mode == "crypto"
                       else [s.upper() for s in config.WATCHLIST])
            bars = (fetcher or fetch_history)(mode, symbols, REVIEW_DAYS[mode])
            result = review_mode(mode, bars, base, current, run=runner,
                                 offset=now.astimezone(ET).toordinal(),
                                 used_oos=used_oos_dates(state, mode))
        except Exception as exc:
            result = {"mode": mode, "accepted": None, "why": f"review failed: {exc}"}
        fresh = [str(d) for d in (result.get("oos_dates") or [])]
        if fresh:
            used_by_mode[mode] = sorted(set(used_oos_dates(state, mode)) | set(fresh))
        if result.get("accepted"):
            state["tuned"].setdefault(mode, {}).update(result["accepted"])
        results.append(result)
        _log("learning_review", mode=mode, accepted=bool(result.get("accepted")),
             change=result.get("accepted"), why=result.get("why"))
    entry = {"date": now.astimezone(ET).date().isoformat(),
             "at": now.isoformat(timespec="seconds"), "results": results}
    state["reviews"] = (state.get("reviews") or [])[-13:] + [entry]
    state["last_review_date"] = entry["date"]
    save_state(state)
    _param_cache["tuned"] = None
    return entry


def review_due(now=None, state=None):
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ET)
    if local.weekday() >= 5:
        return False
    if (local.hour, local.minute) < REVIEW_TIME_ET:
        return False
    state = state if state is not None else load_state()
    return state.get("last_review_date") != local.date().isoformat()


def run_loop(client_factory=None, sleep=time.sleep, interval=300):
    """Background thread: refresh stats, distill lessons, run the nightly review."""
    client = None
    while True:
        try:
            if ENABLED:
                snapshot(force=True)
                if client is None and client_factory is not None:
                    try:
                        client = client_factory()
                    except Exception as exc:
                        _log("learning_error", error=f"no model client: {exc}")
                        client_factory = None
                if client is not None:
                    maybe_distill_async(client)
                if review_due():
                    run_review()
        except Exception as exc:
            _log("learning_error", error=str(exc))
        sleep(interval)


# ---- fractional-Kelly sizing ---------------------------------------------
# Kelly is used only as a shrink-only multiplier on the size the risk code and
# the learning gates already allow. It is clamped to [0, 1], so it can never
# raise a position above the current size or past any risk limit.
#
# For a setup's closed trades (returns measured as % of the position's notional,
# so trades of different sizes compare fairly):
#   p  = win rate, shrunk toward 0 with a Wilson lower bound (z = KELLY_Z)
#   b  = average win / average loss (payoff ratio)
#   f* = p - (1 - p) / b            full Kelly, as a fraction of the stake at risk
#   position fraction of equity = KELLY_FRACTION * f* / average loss (% of notional)
#   multiplier = position fraction / the setup's current median position fraction
# Because stops are tight, quarter-Kelly usually asks for far more than the
# current size, so a proven setup keeps 1.0x. A setup whose proven edge is not
# positive is sized to 0.
#
# "Proven" = out of sample. Each setup's trades are split in time: the first
# 70% pick the verdict, the last 30% (held out) must agree. Both halves need a
# positive Kelly, and the held-out half must have made money. The shrunk win
# rate then sets the size of a proven setup.
KELLY_ENABLED = _flag("KELLY_SIZING", False)
KELLY_FRACTION = min(max(_float("KELLY_FRACTION", 0.25), 0.0), 1.0)
KELLY_Z = _float("KELLY_Z", 1.0)
KELLY_MIN_TRADES = int(_float("KELLY_MIN_TRADES", 12))    # per setup, before judging
KELLY_MIN_HELDOUT = int(_float("KELLY_MIN_HELDOUT", 4))   # held-out trades needed
KELLY_SPLIT = 0.7
KELLY_EXPLORE = min(max(_float("KELLY_EXPLORE_FACTOR", 0.25), 0.0), 1.0)
# What an unproven setup does: "explore" trades it small so it can still earn a
# track record, "keep" leaves today's size, "zero" stands it down completely.
KELLY_UNPROVEN = (os.getenv("KELLY_UNPROVEN") or "explore").strip().lower()
if KELLY_UNPROVEN not in ("explore", "keep", "zero"):
    KELLY_UNPROVEN = "explore"


def _ret(t):
    """Trade result as a fraction of its notional; None when size is unknown."""
    n = t.get("notional")
    if not n:
        return None
    return float(t["pnl"]) / float(n)


def wilson_lower(wins, n, z=None):
    """Lower end of the Wilson interval for a win rate. Shrinks small samples toward 0."""
    z = KELLY_Z if z is None else z
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def kelly_stats(trades, z=None):
    """Win rate, shrunk win rate, payoff ratio and Kelly fraction for a trade list."""
    rets = []
    for t in trades or []:
        r = _ret(t)
        rets.append(r if r is not None else float(t["pnl"]))
    n = len(rets)
    wins = [r for r in rets if r > 0]
    losses = [-r for r in rets if r <= 0]
    out = {"trades": n, "wins": len(wins), "win_rate": (len(wins) / n) if n else 0.0,
           "p_low": wilson_lower(len(wins), n, z), "payoff": None,
           "avg_loss": (sum(losses) / len(losses)) if losses else 0.0,
           "kelly": 0.0, "kelly_low": 0.0, "net": sum(float(t["pnl"]) for t in trades or [])}
    if not n:
        return out
    if not losses:
        # No losing trade yet: payoff is unbounded, Kelly is the shrunk win rate.
        out["kelly"], out["kelly_low"] = out["win_rate"], out["p_low"]
        return out
    if not wins:
        out["payoff"], out["kelly"], out["kelly_low"] = 0.0, -1.0, -1.0
        return out
    b = (sum(wins) / len(wins)) / (sum(losses) / len(losses))
    out["payoff"] = b
    p, pl = out["win_rate"], out["p_low"]
    out["kelly"] = p - (1 - p) / b
    out["kelly_low"] = pl - (1 - pl) / b
    return out


def _median(values):
    vals = sorted(v for v in values if v)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2


def _default_position(book):
    pct = config.CRYPTO_MAX_POSITION_PCT if book == "crypto" else config.MAX_POSITION_PCT
    return float(pct) / 100.0


def kelly_verdict(trades, book="stocks", z=None):
    """Kelly size verdict for one setup. multiplier is always in [0, 1]."""
    items = sorted(trades or [], key=lambda t: t["ts"])
    n = len(items)
    full = kelly_stats(items, z)
    base = {"trades": n, "win_rate": round(full["win_rate"] * 100, 1),
            "p_low": round(full["p_low"] * 100, 1),
            "payoff": None if full["payoff"] is None else round(full["payoff"], 2),
            "kelly": round(full["kelly"], 3), "kelly_low": round(full["kelly_low"], 3)}
    unproven = {"explore": KELLY_EXPLORE, "keep": 1.0, "zero": 0.0}[KELLY_UNPROVEN]
    if n < KELLY_MIN_TRADES:
        return {**base, "status": "unproven", "multiplier": unproven,
                "reason": f"{n} trades, need {KELLY_MIN_TRADES} to judge"}
    cut = int(round(n * KELLY_SPLIT))
    ins, held = items[:cut], items[cut:]
    if len(held) < KELLY_MIN_HELDOUT:
        return {**base, "status": "unproven", "multiplier": unproven,
                "reason": f"only {len(held)} held-out trades, need {KELLY_MIN_HELDOUT}"}
    si, so = kelly_stats(ins, z), kelly_stats(held, z)
    base.update(in_kelly_low=round(si["kelly_low"], 3), oos_trades=len(held),
                oos_win_rate=round(so["win_rate"] * 100, 1),
                oos_payoff=None if so["payoff"] is None else round(so["payoff"], 2),
                oos_kelly_low=round(so["kelly_low"], 3), oos_net=round(so["net"], 2))
    fails = []
    # Proof uses the plain Kelly sign on each half plus held-out profit. The
    # shrunk (lower-bound) win rate is used for the size, not for the yes/no:
    # on a 4-9 trade held-out slice it is too noisy and would stand down a
    # setup that is still making money.
    if si["kelly"] <= 0:
        fails.append("in-sample edge not positive")
    if so["kelly"] <= 0:
        fails.append("held-out edge not positive")
    if so["net"] <= 0:
        fails.append("held-out trades lost money")
    if fails:
        return {**base, "status": "no_edge", "multiplier": 0.0, "reason": "; ".join(fails)}
    # Proven out of sample. Size from quarter-Kelly of the held-out win rate
    # and payoff, capped at today's size. Small-sample shrinkage: the held-out
    # win rate is replaced by its Wilson lower bound, but never cut below half
    # the raw held-out Kelly, so a setup that made money out of sample is
    # trimmed, not switched off, by a noisy 5-9 trade slice.
    b = so["payoff"]
    if b is None:
        k_shrunk = so["p_low"]          # no held-out loss yet
    elif b <= 0:
        k_shrunk = 0.0
    else:
        k_shrunk = so["p_low"] - (1 - so["p_low"]) / b
    k_used = max(k_shrunk, 0.5 * so["kelly"], 0.0)
    f = KELLY_FRACTION * k_used
    avg_loss = so["avg_loss"] or full["avg_loss"]
    current = _median([(t.get("notional") or 0) / t["equity"] for t in items if t.get("equity")]
                      ) or _default_position(book)
    if avg_loss > 0 and all(_ret(t) is not None for t in held):
        target = f / avg_loss
        mult = target / current if current > 0 else 1.0
    else:
        mult = 1.0  # sizes unknown: cannot compare, so keep today's size
    mult = clamp_factor(mult)
    status = "proven"
    return {**base, "status": status, "multiplier": round(mult, 3),
            "shrunk_kelly": round(k_shrunk, 3), "kelly_used": round(k_used, 3),
            "kelly_position_pct": round(f / avg_loss * 100, 1) if avg_loss > 0 else None,
            "current_position_pct": round(current * 100, 1),
            "reason": f"held-out edge positive; {KELLY_FRACTION:g}-Kelly"}


def kelly_for(book, setup, now=None):
    """Live Kelly verdict for a setup. Any failure leaves today's size (1.0)."""
    neutral = {"setup": setup, "status": "off", "multiplier": 1.0, "reason": "Kelly sizing off"}
    if not KELLY_ENABLED:
        return neutral
    try:
        snap = snapshot()
        items = [t for t in snap["trades"].get(book) or [] if t["setup"] == setup]
        return {"setup": setup, **kelly_verdict(items, book)}
    except Exception:
        return {**neutral, "reason": "Kelly unavailable"}


def kelly_factor(book, setup, gate_status=None, now=None):
    """Multiplier in [0, 1] to apply after the learning gates.

    A learning probe (a paused setup's small re-test) is left alone so a setup
    can still prove itself again.
    """
    if not KELLY_ENABLED:
        return 1.0
    if gate_status == "probe":
        return 1.0
    return clamp_factor(kelly_for(book, setup, now).get("multiplier", 1.0))


def kelly_table(book, trades):
    setups = sorted({t["setup"] for t in trades or []})
    rows = []
    for setup in setups:
        v = kelly_verdict([t for t in trades if t["setup"] == setup], book)
        rows.append({"setup": setup, **v})
    return rows


# ---- dashboard -------------------------------------------------------------
def _public_rows(rows, n, worst=False):
    rows = [r for r in rows if r["trades"] >= 2]
    if not worst:
        rows = [r for r in rows if r["w_expectancy"] > 0]
    else:
        rows = [r for r in rows[::-1] if r["w_expectancy"] < 0]
    keep = ("key", "trades", "win_rate", "net_pnl", "expectancy", "w_expectancy",
            "profit_factor", "streak")
    return [{k: (round(r[k], 2) if isinstance(r[k], float) else r[k]) for k in keep}
            for r in rows[:n]]


def kelly_public(snap):
    """Per-setup Kelly verdicts for the dashboard, shown even while Kelly is off."""
    try:
        books = {b: kelly_table(b, (snap["trades"] or {}).get(b) or []) for b in BOOKS}
    except Exception as exc:
        return {"enabled": KELLY_ENABLED, "error": str(exc)}
    return {"enabled": KELLY_ENABLED, "fraction": KELLY_FRACTION,
            "unproven": KELLY_UNPROVEN, "explore_factor": KELLY_EXPLORE,
            "min_trades": KELLY_MIN_TRADES, "books": books}


def public_state():
    if not ENABLED:
        return {"enabled": False}
    try:
        snap = snapshot()
        state = load_state()
        books = {}
        for book in BOOKS:
            data = snap["books"][book]
            o = data["overall"]
            books[book] = {
                "trades": o["trades"], "win_rate": round(o["win_rate"], 1),
                "expectancy": round(o["expectancy"], 2), "w_expectancy": round(o["w_expectancy"], 2),
                "net_pnl": round(o["net_pnl"], 2),
                "top_setups": _public_rows(data["by_setup"], 3),
                "bottom_setups": _public_rows(data["by_setup"], 3, worst=True),
                "top_symbols": _public_rows(data["by_symbol"], 3),
                "bottom_symbols": _public_rows(data["by_symbol"], 3, worst=True),
                "best_hours": _public_rows(data["by_hour"], 2),
                "gates": snap["gates"].get(book, [])[:12],
            }
        reviews = state.get("reviews") or []
        return {
            "enabled": True,
            "generated_at": snap["generated_at"],
            "rules": {"min_trades": MIN_TRADES, "cooldown_hours": COOLDOWN_HOURS,
                      "half_life_days": HALF_LIFE_DAYS, "probe_factor": PROBE_FACTOR,
                      "weak_factor": WEAK_FACTOR},
            "books": books,
            "lessons": recent_lessons(None, 6),
            "tuned": state.get("tuned") or {},
            "last_review": reviews[-1] if reviews else None,
            "kelly": kelly_public(snap),
        }
    except Exception as exc:
        return {"enabled": True, "error": str(exc)}


def _log(kind, **data):
    try:
        from agent import log
        log(kind, **data)
    except Exception:
        return
