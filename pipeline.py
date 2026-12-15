"""Read-only view of how far the bot's decision pipeline got, built from the event log.

Display only. Nothing here places an order, changes a limit, or touches the books.
The dashboard uses it for the pipeline strip and the plain-language signal line.

Every stage below is a real step in the code, and every event type is one the
code actually logs:

  stocks  DATA + SIGNALS  agent.Trader.cycle -> market.rank_signals        cycle_start
          AI DECISION     agent.Trader._converse (Claude + tools)          thought, summary, tool
          RISK GATE       risk.RiskManager (order checks, daily loss)      blocked, declined, halted
          EXECUTOR        agent.Trader.place_order / _take_best (fallback) trade (open), fallback
          EXIT MANAGER    agent.Trader.place_order (close), _flatten_equities  trade (close), flatten
          SETUP P&L       setup_pnl.SetupLedger                            setup_pnl (stock)
  crypto  DATA + SIGNALS  crypto_agent.CryptoTrader.cycle -> crypto_market crypto_account
          RISK GATE       crypto_risk.CryptoRisk (order checks, daily loss) crypto_blocked, crypto_declined, crypto_halt
          EXECUTOR        crypto_agent.CryptoTrader._enter                 crypto_trade
          EXIT MANAGER    crypto_agent._enforce_exits / flatten            crypto_stop, crypto_target, crypto_trail, crypto_flatten
          SETUP P&L       setup_pnl.SetupLedger                            setup_pnl (crypto)

The crypto engine is rule based, so it has no AI DECISION stage. Position sizing
happens inside place_order / crypto_qty_for and logs no event of its own, so it
has no box. The periodic setup_pnl_summary heartbeat is ignored on purpose: it
fires on a timer, not because a decision was made.
"""
import json
import os
from datetime import datetime

# "intent" narrows the shared trade event: open orders feed the executor, close
# orders feed the exit manager. "asset_class" splits setup_pnl by book.
STAGES = [
    {"id": "stocks_data", "book": "stocks", "label": "DATA + SIGNALS", "module": "market.py",
     "types": ["cycle_start"]},
    {"id": "stocks_agent", "book": "stocks", "label": "AI DECISION", "module": "agent.py",
     "types": ["thought", "summary", "tool"]},
    {"id": "stocks_risk", "book": "stocks", "label": "RISK GATE", "module": "risk.py",
     "types": ["blocked", "declined", "halted"]},
    {"id": "stocks_exec", "book": "stocks", "label": "EXECUTOR", "module": "broker.py",
     "types": ["trade", "fallback"], "intent": "open"},
    {"id": "stocks_exit", "book": "stocks", "label": "EXIT MANAGER", "module": "agent.py",
     "types": ["trade", "flatten"], "intent": "close"},
    {"id": "stocks_pnl", "book": "stocks", "label": "SETUP P&L", "module": "setup_pnl.py",
     "types": ["setup_pnl"], "asset_class": "stock"},
    {"id": "crypto_data", "book": "crypto", "label": "DATA + SIGNALS", "module": "crypto_market.py",
     "types": ["crypto_account"]},
    {"id": "crypto_risk", "book": "crypto", "label": "RISK GATE", "module": "crypto_risk.py",
     "types": ["crypto_blocked", "crypto_declined", "crypto_halt"]},
    {"id": "crypto_exec", "book": "crypto", "label": "EXECUTOR", "module": "crypto_agent.py",
     "types": ["crypto_trade"]},
    {"id": "crypto_exit", "book": "crypto", "label": "EXIT MANAGER", "module": "crypto_agent.py",
     "types": ["crypto_stop", "crypto_target", "crypto_trail", "crypto_flatten"]},
    {"id": "crypto_pnl", "book": "crypto", "label": "SETUP P&L", "module": "setup_pnl.py",
     "types": ["setup_pnl"], "asset_class": "crypto"},
]

# Events that count as a bot decision for the signal line, newest wins.
DECISION_TYPES = (
    "trade", "fallback", "blocked", "declined", "halted", "flatten",
    "crypto_trade", "crypto_blocked", "crypto_declined", "crypto_halt",
    "crypto_stop", "crypto_target", "crypto_flatten",
)

WINDOW_MINUTES = 60
DETAIL_MAX = 110


def tail_rows(path, max_bytes=800_000):
    """Last events from the log file. Reads only the end of the file, so a large
    log does not slow down the 10 second dashboard poll."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()  # drop the partial first line
            raw = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _parse(ts):
    try:
        return datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None


def _num(value):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float("inf") else None


def _qty(value):
    n = _num(value)
    if n is None:
        return ""
    n = abs(n)
    return f"{n:.0f}" if n == int(n) else f"{n:.6f}".rstrip("0").rstrip(".")


def _price(value):
    n = _num(value)
    if n is None:
        return ""
    digits = 2 if n >= 1000 else 4 if n >= 1 else 6
    return "$" + f"{n:,.{digits}f}"


def _money(value):
    n = _num(value)
    if n is None:
        return ""
    return ("-" if n < 0 else "+") + "$" + f"{abs(n):,.2f}"


def _clip(text, limit=DETAIL_MAX):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def matches(stage, row):
    """True when this log row is an event the stage handles."""
    if row.get("type") not in stage["types"]:
        return False
    if "intent" in stage and row.get("type") == "trade" and (row.get("intent") or "open") != stage["intent"]:
        return False
    if "asset_class" in stage:
        klass = "crypto" if row.get("asset_class") == "crypto" else "stock"
        if klass != stage["asset_class"]:
            return False
    return True


def describe(row):
    """One plain-language line for an event, using only fields the event carries.
    A score is added only when the event has one."""
    kind = row.get("type")
    sym = row.get("symbol") or ""
    side = str(row.get("side") or "").lower()
    setup = row.get("setup")
    score = _num(row.get("score"))

    if kind in ("crypto_trade", "trade", "fallback"):
        crypto = kind.startswith("crypto_")
        action = "BUY" if side == "buy" else "SELL" if side == "sell" else side.upper()
        parts = [sym] if sym else []
        if crypto:
            parts.append("long")
        if setup:
            parts.append(str(setup))
        if score is not None:
            parts.append(f"score {score:.2f}")
        label = ("EXIT " if kind == "trade" and row.get("intent") == "close" else "") + action
        price = _price(row.get("price"))
        size = " ".join(x for x in (_qty(row.get("qty")), "@ " + price if price else "") if x)
        parts.append((label + " " + size).strip())
        if kind == "fallback":
            parts.append("fallback")
        return _clip(" · ".join(p for p in parts if p))
    if kind in ("blocked", "crypto_blocked"):
        return _clip("blocked: " + str(row.get("why") or "risk rule") + (f" ({sym})" if sym else ""))
    if kind in ("declined", "crypto_declined"):
        return _clip("no entry: " + str(row.get("why") or "nothing passed the book"))
    if kind in ("halted", "crypto_halt"):
        return _clip("halted: " + str(row.get("why") or "daily loss limit"))
    if kind in ("crypto_stop", "crypto_target"):
        word = "target hit" if kind == "crypto_target" else "stopped out"
        price = _price(row.get("price"))
        return _clip(" · ".join(x for x in (sym, word, "@ " + price if price else "", _money(row.get("pnl"))) if x))
    if kind == "crypto_trail":
        return _clip((sym + " trail stop " + _price(row.get("stop"))).strip())
    if kind in ("flatten", "crypto_flatten"):
        return _clip("closed positions: " + str(row.get("why") or "flatten"))
    if kind == "cycle_start":
        signals = row.get("signals")
        return f"{signals} signals ranked" if signals is not None else "cycle started"
    if kind == "crypto_account":
        return "cycle snapshot"
    if kind == "setup_pnl":
        return _clip(" · ".join(x for x in (sym, str(row.get("setup") or ""), str(row.get("reason") or ""), _money(row.get("pnl"))) if x))
    if kind in ("thought", "summary"):
        return _clip(row.get("text") or row.get("summary") or "")
    if kind == "tool":
        return _clip("tool: " + str(row.get("name") or ""))
    return _clip(row.get("why") or row.get("text") or row.get("error") or "")


def _tone(row):
    kind = row.get("type")
    if kind in ("blocked", "crypto_blocked", "halted", "crypto_halt", "crypto_stop"):
        return "bad"
    if kind in ("declined", "crypto_declined", "flatten", "crypto_flatten"):
        return "warn"
    if kind in ("trade", "fallback", "crypto_trade", "crypto_target"):
        return "good"
    return "info"


def _age(now, when):
    return max(0, int((now - when).total_seconds())) if when else None


def build(rows, now=None):
    """Per-stage last-event info plus the latest decision.

    rows are log rows, oldest first. now is only used for ages; the log is
    stamped with the server's own clock, so the server's clock is the right one.
    """
    now = now or datetime.now()
    stages = []
    for stage in STAGES:
        last = None
        count = 0
        for row in rows:
            if not matches(stage, row):
                continue
            last = row
            when = _parse(row.get("ts"))
            if when is not None and 0 <= (now - when).total_seconds() <= WINDOW_MINUTES * 60:
                count += 1
        stages.append({
            "id": stage["id"], "book": stage["book"], "label": stage["label"], "module": stage["module"],
            "types": list(stage["types"]),
            "last_ts": last.get("ts") if last else None,
            "last_type": last.get("type") if last else None,
            "age_s": _age(now, _parse(last.get("ts"))) if last else None,
            "count_1h": count,
            "detail": describe(last) if last else "",
        })
    signal = None
    for row in reversed(rows):
        if row.get("type") in DECISION_TYPES:
            signal = {
                "ts": row.get("ts"), "type": row.get("type"), "tone": _tone(row),
                "text": describe(row),
                "book": "crypto" if str(row.get("type", "")).startswith("crypto_") else "stocks",
                "age_s": _age(now, _parse(row.get("ts"))),
                "score": _num(row.get("score")),
            }
            break
    return {"stages": stages, "signal": signal, "window_minutes": WINDOW_MINUTES,
            "server_time": now.isoformat(timespec="seconds")}
