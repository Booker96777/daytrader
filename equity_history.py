"""Persistent equity curve and trade markers for the Stocks and Crypto books.

This is a pure recorder. It never touches cash, sizing, risk, or orders. The
virtual books call it with figures they already computed, and the dashboard
reads the curve back through GET /api/state (books.<name>.chart).

What is kept per book:

* points   - {ts, equity, cash, deployed, day_pnl, total_pnl}. ts is ISO-8601
  UTC. A point is written at the first sync (the starting anchor), then at most
  every POINT_MIN_SECONDS, and only when POINT_HEARTBEAT_SECONDS passed or the
  equity moved by at least POINT_MOVE_DOLLARS. Every fill forces one.
* markers  - one per fill: {id, ts, book, symbol, side, qty, price, pnl, reason,
  setup, equity, kind}. kind is "entry" or "exit". pnl is the realized P&L of
  the closed part (net of the crypto taker fee), None for entries.
* basis    - the average cost of each open symbol, used only to price the
  realized P&L shown on exit markers. It does not feed any book figure.

Pruning keeps the file and the API payload bounded: full resolution for the
last FULL_RES_HOURS, one point per 5 minutes up to MID_RES_DAYS, one per 30
minutes beyond that, always keeping the first (anchor) point, with a hard cap
of MAX_POINTS. Markers are kept up to MAX_MARKERS (oldest dropped first).

The file lives next to VIRTUAL_BOOKS_FILE (virtual_books_history.json) so on
Railway it lands on the same /data volume. EQUITY_HISTORY_FILE overrides it.
"""
import json
import os
import threading
from datetime import datetime, timezone

POINT_MIN_SECONDS = 5.0
POINT_HEARTBEAT_SECONDS = 60.0
POINT_MOVE_DOLLARS = 0.50
FULL_RES_HOURS = 24
MID_RES_DAYS = 7
MID_BUCKET_SECONDS = 300
OLD_BUCKET_SECONDS = 1800
MAX_POINTS = 3000
PRUNE_AT = 3600
MAX_MARKERS = 1000
API_MAX_POINTS = 1000
SAVE_EVERY_SECONDS = 15.0
STALE_MARKER_SECONDS = 90.0
BOOKS = ("stocks", "crypto")


def iso(when):
    """Seconds-precision ISO-8601 UTC with a Z suffix."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text):
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _epoch(text):
    value = parse(text)
    return value.timestamp() if value else 0.0


def _r2(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def downsample(points, now, max_points=None):
    """Thin old points. Recent points stay whole, the first point always stays."""
    if not points:
        return []
    max_points = MAX_POINTS if max_points is None else max_points
    now_ts = now.timestamp()
    keep = []
    last_key = None
    for p in points:
        age = now_ts - _epoch(p["ts"])
        if age <= FULL_RES_HOURS * 3600:
            size = 0
        elif age <= MID_RES_DAYS * 86400:
            size = MID_BUCKET_SECONDS
        else:
            size = OLD_BUCKET_SECONDS
        if size == 0:
            keep.append(p)
            last_key = None
            continue
        key = (size, int(_epoch(p["ts"]) // size))
        if last_key == key and keep:
            keep[-1] = p  # newest point of the bucket wins
        else:
            keep.append(p)
            last_key = key
    if keep[0] is not points[0]:
        keep.insert(0, points[0])
    while len(keep) > max_points:
        half = len(keep) // 2
        older = keep[:half]
        keep = older[:1] + older[1::2] + keep[half:]
    return keep


def thin(points, limit=API_MAX_POINTS):
    """Evenly thin the older half so the payload stays small. Newest stays whole."""
    if len(points) <= limit:
        return list(points)
    recent_n = limit // 2
    older, recent = points[:-recent_n], points[-recent_n:]
    want = limit - recent_n
    step = len(older) / float(want)
    picked = [older[min(int(i * step), len(older) - 1)] for i in range(want)]
    picked[0] = older[0]
    return picked + recent


def _blank_book():
    return {"points": [], "markers": [], "basis": {}, "seeded": False}


class EquityHistory:
    """Thread-safe, persisted equity snapshots and trade markers per book."""

    def __init__(self, path=None):
        self.path = path
        self._lock = threading.RLock()
        self.books = {name: _blank_book() for name in BOOKS}
        self._dirty = False
        self._last_save = 0.0
        self.meta = {}
        self.load()

    # ---- persistence --------------------------------------------------
    def load(self):
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return
        stored = payload.get("books") if isinstance(payload, dict) else None
        if not isinstance(stored, dict):
            return
        with self._lock:
            self.meta = dict(payload.get("meta") or {})
            for name in BOOKS:
                raw = stored.get(name)
                if not isinstance(raw, dict):
                    continue
                book = _blank_book()
                book["points"] = [p for p in raw.get("points") or []
                                  if isinstance(p, dict) and p.get("ts") and p.get("equity") is not None]
                book["markers"] = [m for m in raw.get("markers") or [] if isinstance(m, dict) and m.get("ts")]
                book["basis"] = dict(raw.get("basis") or {})
                book["seeded"] = bool(raw.get("seeded"))
                self.books[name] = book

    def save(self):
        if not self.path:
            return
        with self._lock:
            tmp = self.path + ".tmp"
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp, "w") as handle:
                json.dump({"version": 1, "meta": self.meta, "books": self.books}, handle, separators=(",", ":"))
            os.replace(tmp, self.path)
            self._dirty = False
            self._last_save = _now_ts()

    def flush(self):
        if self._dirty:
            self.save()

    def _touch(self, force):
        self._dirty = True
        if force or _now_ts() - self._last_save >= SAVE_EVERY_SECONDS:
            self.save()

    def reset(self, stamp, now=None):
        """Archive the current file as <name>.pre-reset-<stamp>.json and start empty.

        Returns the archive path (None when there was no file). The new file
        carries meta.reset_at so the chart shows where it restarted.
        """
        with self._lock:
            archived = None
            if self.path and os.path.exists(self.path):
                root, ext = os.path.splitext(self.path)
                archived = root + ".pre-reset-" + stamp + (ext or ".json")
                os.replace(self.path, archived)
            self.books = {name: _blank_book() for name in BOOKS}
            self.meta = {"reset_at": iso(now or datetime.now(timezone.utc)), "archived": archived}
            self._touch(True)
            return archived

    # ---- snapshots ----------------------------------------------------
    def has_points(self, book):
        return bool(self.books[book]["points"])

    def snapshot(self, book, *, equity, cash, deployed, day_pnl, total_pnl, now, force=False, vault=None):
        """Record one point if the throttle allows it (or force). Returns True if written.

        equity is the book's trading equity. vault, when given, adds the profit
        vault and total (trading + vault) to the point.
        """
        with self._lock:
            data = self.books[book]
            points = data["points"]
            point = {"ts": iso(now), "equity": _r2(equity), "cash": _r2(cash),
                     "deployed": _r2(deployed), "day_pnl": _r2(day_pnl), "total_pnl": _r2(total_pnl)}
            if vault is not None:
                point["vault"] = _r2(vault)
                point["total"] = _r2(float(equity) + float(vault))
            if points and not force:
                last = points[-1]
                elapsed = now.timestamp() - _epoch(last["ts"])
                moved = abs(point["equity"] - float(last["equity"]))
                if elapsed < POINT_MIN_SECONDS:
                    return False
                if elapsed < POINT_HEARTBEAT_SECONDS and moved < POINT_MOVE_DOLLARS:
                    return False
            if points and point["ts"] < points[-1]["ts"]:
                point["ts"] = points[-1]["ts"]  # never go backwards on clock skew
            if points and point["ts"] == points[-1]["ts"]:
                points[-1] = point  # same second: keep the newest figures
            else:
                points.append(point)
            if len(points) > PRUNE_AT:
                data["points"] = downsample(points, now)
            self._touch(force)
            return True

    def prune(self, now=None):
        with self._lock:
            now = now or datetime.now(timezone.utc)
            for data in self.books.values():
                data["points"] = downsample(data["points"], now)
                if len(data["markers"]) > MAX_MARKERS:
                    data["markers"] = data["markers"][-MAX_MARKERS:]
            self._touch(True)

    # ---- cost basis (marker P&L only) ---------------------------------
    def seed_basis(self, book, entries):
        """entries: {symbol: (signed_qty, avg_entry)}. Only fills an unseeded book."""
        with self._lock:
            data = self.books[book]
            if data["seeded"]:
                return
            for sym, (qty, avg) in entries.items():
                if qty and avg and float(avg) > 0:
                    data["basis"][sym] = {"qty": float(qty), "avg": float(avg)}
            data["seeded"] = True
            self._touch(True)

    def is_seeded(self, book):
        return self.books[book]["seeded"]

    def _apply_basis(self, data, symbol, side, qty, price, fee):
        """Update the average cost. Returns (kind, realized pnl or None)."""
        delta = qty if side == "buy" else -qty
        cur = data["basis"].get(symbol)
        if not cur or abs(float(cur["qty"])) < 1e-12:
            if side == "sell":
                return "exit", None  # closing something opened before we kept a basis
            data["basis"][symbol] = {"qty": delta, "avg": price}
            return "entry", None
        held = float(cur["qty"])
        if held * delta > 0:
            total = held + delta
            cur["avg"] = (float(cur["avg"]) * abs(held) + price * qty) / abs(total)
            cur["qty"] = total
            return "entry", None
        closing = min(abs(delta), abs(held))
        direction = 1.0 if held > 0 else -1.0
        gross = (price - float(cur["avg"])) * closing * direction
        pnl = gross - (fee * closing / qty if qty else 0.0)
        left = held + delta
        if abs(left) < 1e-9:
            data["basis"].pop(symbol, None)
        elif left * held > 0:
            cur["qty"] = left
        else:  # flipped through zero: the remainder opens the other way
            data["basis"][symbol] = {"qty": left, "avg": price}
        return "exit", pnl

    # ---- markers ------------------------------------------------------
    def add_marker(self, book, *, marker_id, symbol, side, qty, price, fee, when, reason="", setup=None):
        """Record a fill marker. equity stays None until resolve_pending fills it."""
        with self._lock:
            data = self.books[book]
            if marker_id and any(m.get("id") == marker_id for m in data["markers"][-200:]):
                return None
            kind, pnl = self._apply_basis(data, symbol, side, float(qty), float(price), float(fee or 0.0))
            marker = {"id": marker_id, "ts": iso(when), "book": book, "symbol": symbol, "side": side,
                      "qty": float(qty), "price": float(price),
                      "pnl": None if pnl is None else _r2(pnl),
                      "reason": reason or "", "setup": setup, "equity": None, "kind": kind}
            data["markers"].append(marker)
            if len(data["markers"]) > MAX_MARKERS:
                data["markers"] = data["markers"][-MAX_MARKERS:]
            self._touch(True)
            return marker

    def has_pending(self, book):
        return any(m.get("equity") is None for m in self.books[book]["markers"])

    def resolve_pending(self, book, equity, now):
        """Give new markers the book equity. Old fills use the curve at their time."""
        with self._lock:
            data = self.books[book]
            changed = False
            for m in data["markers"]:
                if m.get("equity") is not None:
                    continue
                age = now.timestamp() - _epoch(m["ts"])
                value = None
                if age > STALE_MARKER_SECONDS:
                    value = self._curve_at(data["points"], _epoch(m["ts"]))
                m["equity"] = _r2(equity if value is None else value)
                changed = True
            if changed:
                self._touch(True)
            return changed

    @staticmethod
    def _curve_at(points, at):
        if not points:
            return None
        if at <= _epoch(points[0]["ts"]):
            return float(points[0]["equity"])
        prev = points[0]
        for p in points[1:]:
            t = _epoch(p["ts"])
            if t >= at:
                t0 = _epoch(prev["ts"])
                if t <= t0:
                    return float(p["equity"])
                frac = (at - t0) / (t - t0)
                return float(prev["equity"]) + (float(p["equity"]) - float(prev["equity"])) * frac
            prev = p
        return float(points[-1]["equity"])

    # ---- read ---------------------------------------------------------
    def chart(self, book, baseline=None, max_points=API_MAX_POINTS):
        """Bounded payload for the dashboard."""
        with self._lock:
            data = self.books[book]
            points = thin(data["points"], max_points)
            markers = [dict(m) for m in data["markers"] if m.get("equity") is not None]
            return {
                "points": [dict(p) for p in points],
                "markers": markers,
                "baseline": None if baseline is None else _r2(baseline),
                "point_count": len(data["points"]),
                "marker_count": len(markers),
                "first_ts": data["points"][0]["ts"] if data["points"] else None,
                "last_ts": data["points"][-1]["ts"] if data["points"] else None,
                "reset_at": self.meta.get("reset_at"),
            }


def _now_ts():
    return datetime.now(timezone.utc).timestamp()


def history_path_for(books_path, env=None):
    """EQUITY_HISTORY_FILE, else a sibling of the books file, else None (memory only)."""
    env = os.environ if env is None else env
    explicit = str(env.get("EQUITY_HISTORY_FILE") or "").strip()
    if explicit:
        return explicit
    if not books_path:
        return None
    return os.path.join(os.path.dirname(books_path), "virtual_books_history.json")
