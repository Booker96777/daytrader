"""Per-setup P&L for closed stock and crypto trades.

The live loops record an open when they submit an entry and a close when
the position is flattened. The file is the same shape of atomic JSON write
as crypto_state.json, so a restart keeps the setup name on the lot. Nothing
here submits an order or changes a stop.

`compute_stats` is also what the backtester prints, so a live setup and a
historical setup are scored the same way.
"""
import json
import os
import re
import threading
from datetime import datetime, timezone

import config

# Longer names first so "ema_pullback" wins over a shorter token inside it.
_SETUPS = (
    "mean_reversion", "ema_pullback", "rolling_range", "failed_break",
    "continuation", "ema_cross", "gap_fade", "gap_go", "or_break",
    "momentum", "vwap",
)
_SPECIFIC_SETUPS = tuple(name for name in _SETUPS if name != "vwap")
_PHRASES = (
    ("opening-range breakout continuation", "continuation"),
    ("opening range breakout continuation", "continuation"),
    ("opening-range breakdown continuation", "continuation"),
    ("opening range breakdown continuation", "continuation"),
    ("breakout continuation", "continuation"),
    ("breakdown continuation", "continuation"),
    ("opening range", "or_break"),
    ("opening-range", "or_break"),
    ("failed break", "failed_break"),
    ("failed-break", "failed_break"),
    ("mean reversion", "mean_reversion"),
    ("mean-reversion", "mean_reversion"),
    ("gap-and-go", "gap_go"),
    ("gap and go", "gap_go"),
    ("gap-fade", "gap_fade"),
    ("gap fade", "gap_fade"),
    ("ema pullback", "ema_pullback"),
    ("pullback to ema", "ema_pullback"),
    ("pullback to the fast ema", "ema_pullback"),
    ("ema cross", "ema_cross"),
    ("ema9/20", "ema_cross"),
    ("rolling range", "rolling_range"),
    ("rolling-range", "rolling_range"),
    ("vwap reclaim", "vwap"),
    ("vwap rejection", "vwap"),
    ("momentum", "momentum"),
    ("continuation", "continuation"),
)
_OR_BREAK_RE = re.compile(r"\bor[\s_-]+break(?:out|down)?\b")
_NON_EXIT_STOP_RE = re.compile(r"\b(?:resting|cancel(?:led|ed|ing)?(?:\s+\w+){0,2})\s+stop\b")

_GUARD = threading.Lock()
_LEDGER = None
_SUMMARY_MINUTES = 5


def canonical_setup(explicit=None, reason=None):
    """Map a free-text reason or an explicit setup token onto a setup name.

    Specific setup tokens and phrases (including "OR breakout"/"OR breakdown",
    gap-and-go, EMA crosses, and explicit "VWAP reclaim"/"VWAP rejection")
    always take precedence over a bare mention of "vwap" in context text
    such as "above VWAP" or "stop at VWAP".
    """
    token = str(explicit or "").strip().lower().replace("-", "_").replace(" ", "_")
    if token in _SETUPS:
        return token
    text = f"{explicit or ''} {reason or ''}".lower()
    folded = text.replace("-", "_")
    # Collect all specific matches (position, -length, setup) so the earliest
    # explicit setup mention wins (and longer phrases win ties at the same spot).
    matches = []
    for name in _SPECIFIC_SETUPS:
        idx = folded.find(name)
        if idx >= 0:
            matches.append((idx, -len(name), name))
    for phrase, name in _PHRASES:
        idx = text.find(phrase)
        if idx >= 0:
            matches.append((idx, -len(phrase), name))
    m = _OR_BREAK_RE.search(text)
    if m is not None:
        matches.append((m.start(), -(m.end() - m.start()), "or_break"))
    if matches:
        matches.sort()
        return matches[0][2]
    if "vwap" in text:
        return "vwap"
    return "unknown"


def canonical_exit(reason):
    """stop, target, trail, eod, halt, or manual."""
    text = str(reason or "").lower()
    if "daily loss" in text or "halt" in text:
        return "halt"
    if "end of day" in text or text.strip() == "eod":
        return "eod"
    if "trail" in text:
        return "trail"
    cleaned = _NON_EXIT_STOP_RE.sub("", text)
    stop_idx = cleaned.find("stop")
    target_idx = cleaned.find("target")
    if stop_idx >= 0 and target_idx >= 0:
        return "stop" if stop_idx < target_idx else "target"
    if target_idx >= 0:
        return "target"
    if stop_idx >= 0:
        return "stop"
    return "manual"


def max_drawdown(pnls):
    """Peak-to-trough of a cumulative P&L series, in dollars."""
    equity = peak = 0.0
    worst = 0.0
    for pnl in pnls:
        equity += float(pnl)
        if equity > peak:
            peak = equity
        drop = peak - equity
        if drop > worst:
            worst = drop
    return worst


def max_drawdown_from_equity(points):
    """Peak-to-trough of an equity curve, in dollars."""
    peak = None
    worst = 0.0
    for value in points:
        value = float(value)
        if peak is None or value > peak:
            peak = value
        drop = peak - value
        if drop > worst:
            worst = drop
    return worst


def compute_stats(trades, drawdown=None):
    """Trades, win rate, average win/loss, average R, profit factor, expectancy."""
    ordered = list(trades or [])
    wins = [t for t in ordered if float(t.get("pnl") or 0) > 0]
    losses = [t for t in ordered if float(t.get("pnl") or 0) <= 0]
    gross_win = sum(float(t.get("pnl") or 0) for t in wins)
    gross_loss = -sum(float(t.get("pnl") or 0) for t in losses)
    net = sum(float(t.get("pnl") or 0) for t in ordered)
    rs = [float(t["r_multiple"]) for t in ordered if t.get("r_multiple") is not None]
    count = len(ordered)
    if drawdown is None:
        drawdown = max_drawdown(float(t.get("pnl") or 0) for t in ordered)
    return {
        "trades": count,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / count * 100) if count else 0.0,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (gross_loss / len(losses)) if losses else 0.0,
        "avg_r": (sum(rs) / len(rs)) if rs else 0.0,
        "profit_factor": (gross_win / gross_loss) if gross_loss else None,
        "expectancy": (net / count) if count else 0.0,
        "net_pnl": net,
        "max_drawdown": float(drawdown),
    }


def group_stats(trades, equity_drawdown=None):
    """Overall, by asset class, and by setup name within an asset class."""
    ordered = sorted(trades or [], key=lambda t: str(t.get("exit_time") or t.get("closed_at") or ""))
    overall = compute_stats(ordered, drawdown=equity_drawdown)
    by_class = {}
    buckets = {}
    for trade in ordered:
        klass = trade.get("asset_class") or "stock"
        by_class.setdefault(klass, []).append(trade)
        buckets.setdefault((trade.get("setup") or "unknown", klass), []).append(trade)
    rows = []
    for (setup, klass), items in buckets.items():
        rows.append({"setup": setup, "asset_class": klass, **compute_stats(items)})
    rows.sort(key=lambda row: (-row["net_pnl"], row["setup"], row["asset_class"]))
    return {
        "overall": overall,
        "by_asset_class": {klass: compute_stats(items) for klass, items in sorted(by_class.items())},
        "by_setup": rows,
    }


def estimate_fee(asset_class, entry, exit_price, qty):
    """Taker fee on a crypto round trip. Stock commission is zero at Alpaca."""
    qty = abs(float(qty or 0))
    if qty <= 0 or asset_class != "crypto":
        return 0.0
    try:
        pct = float(config.CRYPTO_TAKER_FEE_PCT or 0) / 100.0
    except (TypeError, ValueError):
        pct = 0.0
    if pct <= 0:
        return 0.0
    return pct * (abs(float(entry)) + abs(float(exit_price))) * qty


def _iso(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat(timespec="seconds")
    if value:
        return str(value)
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _key(asset_class, symbol):
    klass = "crypto" if asset_class == "crypto" else "stock"
    if klass == "crypto":
        symbol = config.normalize_crypto_symbol(symbol)
    else:
        symbol = str(symbol or "").upper()
    return f"{klass}:{symbol}", klass, symbol


def _r_multiple(pnl, entry, stop, qty):
    try:
        risk = abs(float(entry) - float(stop)) * abs(float(qty))
    except (TypeError, ValueError):
        return None
    if risk <= 1e-12:
        return None
    return float(pnl) / risk


class SetupLedger:
    def __init__(self, path=None):
        self.path = path
        self.opens = {}
        self.trades = []
        self.last_summary = None
        self._lock = threading.Lock()
        self.load()

    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return
        self.opens = dict(payload.get("opens") or {})
        self.trades = list(payload.get("trades") or [])

    def save(self):
        if not self.path:
            return
        payload = {"opens": self.opens, "trades": self.trades}
        tmp = self.path + ".tmp"
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        with open(tmp, "w") as handle:
            json.dump(payload, handle)
        os.replace(tmp, self.path)

    def record_open(self, *, symbol, asset_class, side, qty, entry, stop=None, target=None,
                    setup=None, reason="", quality=None, opened_at=None, replace=False):
        """Remember the setup on a new lot. Adding to the same side averages the entry.

        Pass replace=True when opening from flat so a stale lot left behind by a
        broker-side stop cannot leak its old entry, setup, or reason into the new trade.
        """
        key, klass, symbol = _key(asset_class, symbol)
        side = "short" if str(side).lower() == "short" else "long"
        try:
            qty = abs(float(qty))
            entry = float(entry)
        except (TypeError, ValueError):
            return None
        if qty <= 0 or entry <= 0:
            return None
        with self._lock:
            lot = None if replace else self.opens.get(key)
            if lot and lot.get("side") != side:
                lot = None
            if lot:
                total = float(lot["qty"]) + qty
                lot["entry"] = (float(lot["entry"]) * float(lot["qty"]) + entry * qty) / total
                lot["qty"] = total
                if stop not in (None, ""):
                    lot["stop"] = float(stop)
                    if lot.get("initial_stop") in (None, ""):
                        lot["initial_stop"] = float(stop)
                if target not in (None, ""):
                    lot["target"] = float(target)
            else:
                stop_val = None if stop in (None, "") else float(stop)
                lot = {
                    "symbol": symbol,
                    "asset_class": klass,
                    "side": side,
                    "qty": qty,
                    "entry": entry,
                    "stop": stop_val,
                    "initial_stop": stop_val,
                    "target": None if target in (None, "") else float(target),
                    "setup": canonical_setup(setup, reason),
                    "quality": quality,
                    "reason": reason or "",
                    "opened_at": _iso(opened_at),
                }
            self.opens[key] = lot
            self.save()
            return dict(lot)

    def update_stop(self, *, symbol, asset_class, stop):
        """Update the active stop on an open lot while preserving initial_stop for R."""
        key, _klass, _symbol = _key(asset_class, symbol)
        try:
            stop_val = float(stop)
        except (TypeError, ValueError):
            return None
        with self._lock:
            lot = self.opens.get(key)
            if not lot:
                return None
            if lot.get("initial_stop") in (None, ""):
                lot["initial_stop"] = lot.get("stop")
            lot["stop"] = stop_val
            self.save()
            return dict(lot)

    def record_close(self, *, symbol, asset_class, exit_price, reason, qty=None,
                     entry=None, stop=None, setup=None, side=None, closed_at=None):
        """Close `qty` (or the whole lot) and append a realized trade. Persists and logs."""
        key, klass, symbol = _key(asset_class, symbol)
        try:
            exit_price = float(exit_price)
        except (TypeError, ValueError):
            return None
        if exit_price <= 0:
            return None
        with self._lock:
            lot = self.opens.get(key)
            if lot:
                side = lot.get("side") or "long"
                entry = float(lot["entry"])
                stop = (lot.get("initial_stop") if lot.get("initial_stop") not in (None, "") else lot.get("stop")) if stop in (None, "") else stop
                setup_name = lot.get("setup") or canonical_setup(setup, reason)
                opened_at = lot.get("opened_at")
                quality = lot.get("quality")
                available = float(lot.get("qty") or 0)
            else:
                side = "short" if str(side or "").lower() == "short" else "long"
                if entry in (None, ""):
                    return None
                try:
                    entry = float(entry)
                except (TypeError, ValueError):
                    return None
                setup_name = canonical_setup(setup, reason)
                opened_at = None
                quality = None
                available = None
            if qty in (None, ""):
                closing = available if available is not None else 0.0
            else:
                try:
                    closing = abs(float(qty))
                except (TypeError, ValueError):
                    return None
            if available is not None:
                closing = min(closing, available)
            if closing <= 1e-12 or entry <= 0:
                return None
            if side == "short":
                gross = (entry - exit_price) * closing
            else:
                gross = (exit_price - entry) * closing
            fees = estimate_fee(klass, entry, exit_price, closing)
            net = gross - fees
            trade = {
                "setup": setup_name,
                "asset_class": klass,
                "symbol": symbol,
                "side": side,
                "qty": closing,
                "entry": entry,
                "exit": exit_price,
                "stop": None if stop in (None, "") else float(stop),
                "gross_pnl": gross,
                "fees": fees,
                "pnl": net,
                "r_multiple": _r_multiple(net, entry, stop, closing),
                "exit_reason": canonical_exit(reason),
                "opened_at": opened_at,
                "closed_at": _iso(closed_at),
                "quality": quality,
            }
            if lot:
                left = float(lot["qty"]) - closing
                if left <= 1e-8:
                    self.opens.pop(key, None)
                else:
                    lot["qty"] = left
            self.trades.append(trade)
            self.save()
            stats = self._stats_unlocked(setup_name, klass)
        self._emit(trade, stats)
        return trade

    def _stats_unlocked(self, setup, asset_class):
        matched = [t for t in self.trades
                   if t.get("setup") == setup and t.get("asset_class") == asset_class]
        return compute_stats(matched)

    def _emit(self, trade, stats):
        try:
            from agent import log
            r_value = trade.get("r_multiple")
            log("setup_pnl",
                setup=trade["setup"], asset_class=trade["asset_class"], symbol=trade["symbol"],
                side=trade["side"], qty=trade["qty"], entry=trade["entry"], exit=trade["exit"],
                pnl=round(trade["pnl"], 2),
                r=None if r_value is None else round(r_value, 3),
                reason=trade["exit_reason"], fees=round(trade["fees"], 2),
                trades=stats["trades"], win_rate=round(stats["win_rate"], 1),
                net_pnl=round(stats["net_pnl"], 2),
                expectancy=round(stats["expectancy"], 2))
        except Exception:
            return

    def summary(self):
        with self._lock:
            grouped = group_stats(self.trades)
            recent = []
            for trade in reversed(self.trades[-30:]):
                recent.append({
                    "setup": trade.get("setup"),
                    "asset_class": trade.get("asset_class"),
                    "symbol": trade.get("symbol"),
                    "side": trade.get("side"),
                    "qty": trade.get("qty"),
                    "entry": trade.get("entry"),
                    "exit": trade.get("exit"),
                    "pnl": trade.get("pnl"),
                    "fees": trade.get("fees"),
                    "r_multiple": trade.get("r_multiple"),
                    "exit_reason": trade.get("exit_reason"),
                    "closed_at": trade.get("closed_at"),
                })
        grouped["recent"] = recent
        return grouped

    def log_summary_if_due(self, now=None):
        """One rollup line about every five minutes, once any trade has closed."""
        now = now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        with self._lock:
            if not self.trades:
                return False
            last = self.last_summary
            if last is not None and (now - last).total_seconds() < _SUMMARY_MINUTES * 60:
                return False
            self.last_summary = now
            grouped = group_stats(self.trades)
        overall = grouped["overall"]
        try:
            from agent import log
            log("setup_pnl_summary",
                trades=overall["trades"],
                net_pnl=round(overall["net_pnl"], 2),
                win_rate=round(overall["win_rate"], 1),
                expectancy=round(overall["expectancy"], 2),
                setups=len(grouped["by_setup"]))
        except Exception:
            return False
        return True


def get_ledger():
    global _LEDGER
    with _GUARD:
        if _LEDGER is None:
            _LEDGER = SetupLedger(config.SETUP_PNL_FILE)
        return _LEDGER


def configure_ledger(path):
    """Point the process ledger at `path`. None keeps trades in memory only."""
    global _LEDGER
    with _GUARD:
        _LEDGER = SetupLedger(path)
        return _LEDGER


def reset_ledger(stamp, keep=None):
    """Archive the setup P&L file as <name>.pre-reset-<stamp>.json and start fresh.

    Closed trades start over. Open lots whose "asset_class:SYMBOL" key is in
    keep (positions still held) stay so their close keeps its setup name.
    Returns the archive path, or None when there was no file.
    """
    ledger = get_ledger()
    keep = set(keep or ())
    with ledger._lock:
        archived = None
        if ledger.path and os.path.exists(ledger.path):
            root, ext = os.path.splitext(ledger.path)
            archived = root + ".pre-reset-" + stamp + (ext or ".json")
            os.replace(ledger.path, archived)
        ledger.opens = {k: v for k, v in ledger.opens.items() if k in keep}
        ledger.trades = []
        ledger.last_summary = None
        ledger.save()
    return archived


def public_summary():
    try:
        return get_ledger().summary()
    except Exception as exc:
        return {"overall": compute_stats([]), "by_asset_class": {}, "by_setup": [],
                "recent": [], "error": str(exc)}


def note_open(**kwargs):
    try:
        return get_ledger().record_open(**kwargs)
    except Exception:
        return None


def note_close(**kwargs):
    try:
        return get_ledger().record_close(**kwargs)
    except Exception:
        return None


def log_summary_if_due(now=None):
    try:
        return get_ledger().log_summary_if_due(now)
    except Exception:
        return False


def track_stock_order(intent, symbol, qty, side, price, stop, target, reason, held):
    """After a stock order is accepted. Opens remember the setup; closes realize it."""
    try:
        if intent == "open":
            held_qty = abs(float((held or {}).get("qty") or 0))
            note_open(
                symbol=symbol, asset_class="stock",
                side="long" if side == "buy" else "short",
                qty=qty, entry=price, stop=stop, target=target, reason=reason or "",
                replace=held_qty <= 1e-8,
            )
            return
        if intent != "close":
            return
        held_side = str((held or {}).get("side") or "").lower()
        if held_side not in ("long", "short"):
            held_side = "long" if side == "sell" else "short"
        entry = (held or {}).get("avg_entry")
        note_close(
            symbol=symbol, asset_class="stock", qty=qty, exit_price=price,
            reason=reason or "manual", entry=entry, side=held_side,
        )
    except Exception:
        return


def track_flatten(positions, reason):
    """Book equity positions that were flattened outside place_order."""
    try:
        for pos in positions or []:
            if config.is_crypto_position(pos):
                continue
            price = pos.get("price")
            if price in (None, ""):
                price = pos.get("avg_entry")
            if price in (None, ""):
                continue
            side = str(pos.get("side") or "").lower()
            if side not in ("long", "short"):
                side = "short" if float(pos.get("qty") or 0) < 0 else "long"
            note_close(
                symbol=pos.get("symbol"), asset_class="stock",
                qty=abs(float(pos.get("qty") or 0)), exit_price=price,
                reason=reason or "manual", entry=pos.get("avg_entry"), side=side,
            )
    except Exception:
        return
