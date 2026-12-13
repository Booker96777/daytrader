"""Two virtual paper sub-balances on one Alpaca account: Stocks and Crypto.

Alpaca only knows one cash balance. This module splits it into two books so
each engine is sized, capped, and halted against its own money, and the
dashboard can show both side by side.

How a book is kept:

* starting_equity is fixed when the books are first created (50/50 of the
  Alpaca equity by default, overridable with env vars, see below).
* cash starts at starting_equity minus the market value of the positions of
  that asset class that were already open, then moves with every real Alpaca
  fill of that asset class (FILL account activities). A crypto sell is also
  charged the configured taker fee, because Alpaca takes that fee out of the
  USD proceeds. Buys pay their fee in coin, which already shows up in the
  position's market value.
* deployed is the signed market value of the open Alpaca positions of that
  asset class, so equity = cash + deployed.
* unrealized_pnl is Alpaca's unrealized P&L for those positions, measured from
  the moment the books started for positions that were already open.
  realized_pnl is everything else: total_pnl - unrealized_pnl.
* day_start_equity is anchored at the first refresh of each ET day.

Because cash comes from Alpaca's own fills, every exit is booked to the right
side: model closes, stop and target exits, trails, broker-side bracket stops,
end-of-day and halt flattens, and clicks in the Alpaca UI. Stock fills never
touch the crypto book and crypto fills never touch the stock book.

Env vars (read only when the books are first created):

* VIRTUAL_BOOKS_ENABLED   default on. Off keeps the old single-account sizing.
* VIRTUAL_BOOKS_FILE      default virtual_books.json
* EQUITY_HISTORY_FILE     default virtual_books_history.json next to the books
                          file (so a /data volume keeps it across redeploys)
* STOCK_STARTING_EQUITY / CRYPTO_STARTING_EQUITY   dollar amounts
* STOCK_ALLOCATION_PCT / CRYPTO_ALLOCATION_PCT     percent of Alpaca equity

Each book also keeps a persisted equity curve and one trade marker per fill
(see equity_history.py) for the dashboard charts. That recorder only reads the
figures computed here; it never changes cash, sizing, risk, or orders.

Nothing here submits an order or changes a stop.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import config
import equity_history

_ET = ZoneInfo("America/New_York")
BOOKS = ("stocks", "crypto")
LABELS = {"stocks": "Stocks", "crypto": "Crypto"}
_FILL_POLL_SECONDS = 5.0
_SEEN_LIMIT = 500


def _flag(value, default=True):
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() not in ("0", "false", "no", "off")


def _num(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def enabled(env=None):
    env = os.environ if env is None else env
    return _flag(env.get("VIRTUAL_BOOKS_ENABLED"), True)


def book_for_position(pos):
    return "crypto" if config.is_crypto_position(pos) else "stocks"


def book_for_symbol(symbol, asset_class=None):
    if asset_class:
        klass = str(asset_class).lower()
        if klass in ("crypto", "crypto_perp"):
            return "crypto"
        if klass in ("us_equity", "equity", "stock", "stocks"):
            return "stocks"
    return "crypto" if config.is_crypto_symbol(config.normalize_crypto_symbol(symbol)) else "stocks"


def _pos_key(pos):
    sym = pos.get("symbol")
    if config.is_crypto_position(pos):
        return config.normalize_crypto_symbol(sym)
    return str(sym or "").upper()


def _signed_qty(pos):
    qty = float(pos.get("qty") or 0)
    side = str(pos.get("side") or "").lower()
    if side == "short":
        return -abs(qty)
    if side == "long":
        return abs(qty)
    return qty


def _signed_value(pos):
    """Alpaca reports a short's market value as negative. Trust the side."""
    value = float(pos.get("market_value") or 0)
    side = str(pos.get("side") or "").lower()
    if side == "short":
        return -abs(value)
    if side == "long":
        return abs(value)
    return value


def _et_day(now):
    if now is None:
        now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_ET).date().isoformat()


def _parse_time(text):
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def starting_allocation(alpaca_equity, env=None):
    """(stock_start, crypto_start) from env overrides, else a 50/50 split."""
    env = os.environ if env is None else env
    total = max(float(alpaca_equity or 0), 0.0)
    stock_eq = _num(env.get("STOCK_STARTING_EQUITY"))
    crypto_eq = _num(env.get("CRYPTO_STARTING_EQUITY"))
    stock_pct_raw = _num(env.get("STOCK_ALLOCATION_PCT"))
    crypto_pct_raw = _num(env.get("CRYPTO_ALLOCATION_PCT"))
    stock_pct, crypto_pct = stock_pct_raw, crypto_pct_raw
    if stock_pct is None and crypto_pct is None:
        stock_pct = crypto_pct = 50.0
    elif stock_pct is None:
        stock_pct = max(100.0 - crypto_pct, 0.0)
    elif crypto_pct is None:
        crypto_pct = max(100.0 - stock_pct, 0.0)
    # One dollar amount alone: the other book gets the rest of the account.
    if stock_eq is not None and crypto_eq is None and crypto_pct_raw is None:
        crypto_eq = max(total - stock_eq, 0.0)
    if crypto_eq is not None and stock_eq is None and stock_pct_raw is None:
        stock_eq = max(total - crypto_eq, 0.0)
    if stock_eq is None:
        stock_eq = total * max(stock_pct, 0.0) / 100.0
    if crypto_eq is None:
        crypto_eq = total * max(crypto_pct, 0.0) / 100.0
    return max(stock_eq, 0.0), max(crypto_eq, 0.0)


def _basis_from_positions(positions):
    out = {}
    for p in positions or []:
        qty = _signed_qty(p)
        avg = p.get("avg_entry")
        if abs(qty) > 0 and avg not in (None, ""):
            out[_pos_key(p)] = (qty, float(avg))
    return out


def _ledger_context(book, symbol, when):
    """Best-effort (setup, reason) for a fill from the per-setup ledger.

    Entries read the open lot. Exits read the newest closed trade for that
    symbol if it closed within 15 minutes of the fill, else fall back to the
    open lot, else (None, "") - a broker-side stop has no ledger entry.
    """
    import setup_pnl
    ledger = setup_pnl.get_ledger()
    klass = "crypto" if book == "crypto" else "stock"
    key = f"{klass}:{symbol}"
    lot = ledger.opens.get(key) or {}
    stamp = when.timestamp() if when else time.time()
    for trade in reversed(ledger.trades[-200:]):
        if trade.get("symbol") != symbol or trade.get("asset_class") != klass:
            continue
        closed = _parse_time(trade.get("closed_at"))
        if closed is not None and -60 <= stamp - closed.timestamp() <= 900:
            return trade.get("setup"), trade.get("exit_reason") or ""
        break
    return lot.get("setup"), lot.get("reason") or ""


def _fill_fee(book, side, qty, price):
    if book != "crypto" or str(side).lower() == "buy":
        return 0.0
    try:
        pct = float(config.CRYPTO_TAKER_FEE_PCT or 0) / 100.0
    except (TypeError, ValueError):
        pct = 0.0
    return max(pct, 0.0) * abs(qty * price)


class VirtualBooks:
    """Thread-safe, persisted Stocks and Crypto sub-balances."""

    def __init__(self, path=None, env=None, history_path=None, context=None):
        self.path = path
        self.env = os.environ if env is None else env
        self._lock = threading.RLock()
        self.state = None
        self._last_poll = 0.0
        if history_path is None:
            history_path = equity_history.history_path_for(path, self.env)
        self.history = equity_history.EquityHistory(history_path)
        # (book, symbol, kind, when) -> (setup, reason). Overridable in tests.
        self.context = context or _ledger_context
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
        if isinstance(payload, dict) and isinstance(payload.get("books"), dict):
            self.state = payload

    def save(self):
        if not self.path or self.state is None:
            return
        with self._lock:
            tmp = self.path + ".tmp"
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(tmp, "w") as handle:
                json.dump(self.state, handle)
            os.replace(tmp, self.path)

    @property
    def initialized(self):
        return self.state is not None

    # ---- setup --------------------------------------------------------
    def initialize(self, account, positions, now=None):
        """Create both books once. Already-open positions stay with their book."""
        with self._lock:
            if self.state is not None:
                return False
            now = now or datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            alpaca_equity = float((account or {}).get("equity") or 0)
            stock_start, crypto_start = starting_allocation(alpaca_equity, self.env)
            starts = {"stocks": stock_start, "crypto": crypto_start}
            books = {}
            for name in BOOKS:
                mine = [p for p in positions or [] if book_for_position(p) == name]
                open_value = sum(_signed_value(p) for p in mine)
                carry = {}
                for p in mine:
                    qty = _signed_qty(p)
                    if abs(qty) > 0:
                        carry[_pos_key(p)] = {"unrealized": float(p.get("unrealized_pnl") or 0),
                                              "qty": qty}
                start = starts[name]
                books[name] = {
                    "starting_equity": start,
                    "cash": start - open_value,
                    "opening_deployed": open_value,
                    "over_allocated": open_value > start + 1e-6,
                    "carry": carry,
                    "fills": 0,
                    "fees": 0.0,
                    "day": _et_day(now),
                    "day_start_equity": start,
                    "day_start_realized": 0.0,
                }
            self.state = {
                "version": 1,
                "initialized_at": now.isoformat(timespec="seconds"),
                "alpaca_equity_at_start": alpaca_equity,
                "allocation_gap": stock_start + crypto_start - alpaca_equity,
                "fill_cursor": None,
                "seen": [],
                "books": books,
            }
            self.save()
            for name in BOOKS:
                try:
                    self._record_anchor(name, books[name], positions, now)
                except Exception:
                    pass  # the chart must never block the books
            return True

    def _record_anchor(self, name, book, positions, now):
        mine = [p for p in positions or [] if book_for_position(p) == name]
        self.history.seed_basis(name, _basis_from_positions(mine))
        start = float(book["starting_equity"])
        self.history.snapshot(name, equity=start, cash=float(book["cash"]),
                              deployed=float(book["opening_deployed"]), day_pnl=0.0,
                              total_pnl=0.0, now=now, force=True)

    # ---- fills --------------------------------------------------------
    def apply_fill(self, fill):
        """Move one book's cash for one Alpaca fill. Duplicate ids are ignored."""
        with self._lock:
            if self.state is None or not fill:
                return False
            fid = str(fill.get("id") or "")
            if fid and fid in self.state["seen"]:
                return False
            try:
                qty = abs(float(fill.get("qty") or 0))
                price = float(fill.get("price") or 0)
            except (TypeError, ValueError):
                return False
            side = str(fill.get("side") or "").lower()
            if qty <= 0 or price <= 0 or side not in ("buy", "sell", "sell_short"):
                return False
            when = _parse_time(fill.get("time") or fill.get("transaction_time") or "")
            started = _parse_time(self.state.get("initialized_at") or "")
            if when is not None and started is not None and when < started:
                return False
            name = book_for_symbol(fill.get("symbol"), fill.get("asset_class"))
            book = self.state["books"][name]
            notional = qty * price
            fee = _fill_fee(name, side, qty, price)
            book["cash"] = float(book["cash"]) + (-notional if side == "buy" else notional) - fee
            book["fees"] = float(book.get("fees") or 0) + fee
            book["fills"] = int(book.get("fills") or 0) + 1
            if fid:
                self.state["seen"].append(fid)
                self.state["seen"] = self.state["seen"][-_SEEN_LIMIT:]
                self.state["fill_cursor"] = fid
            try:
                self._record_marker(name, fid, fill, side, qty, price, fee, when)
            except Exception:
                pass  # the chart must never block the books
            return True

    def _record_marker(self, name, fid, fill, side, qty, price, fee, when):
        now = datetime.now(timezone.utc)
        symbol = (config.normalize_crypto_symbol(fill.get("symbol")) if name == "crypto"
                  else str(fill.get("symbol") or "").upper())
        when = when or now
        try:
            setup, reason = self.context(name, symbol, when)
        except Exception:
            setup, reason = None, ""
        self.history.add_marker(name, marker_id=fid or None, symbol=symbol, side=side, qty=qty,
                                price=price, fee=fee, when=when, reason=reason or "", setup=setup)

    def sync_fills(self, broker, force=False):
        """Pull new FILL activities since the cursor. No-op for brokers without them."""
        fetch = getattr(broker, "fill_activities", None)
        if fetch is None or self.state is None:
            return 0
        now = time.monotonic()
        if not force and now - self._last_poll < _FILL_POLL_SECONDS:
            return 0
        self._last_poll = now
        applied = 0
        with self._lock:
            cursor = self.state.get("fill_cursor")
            after = self.state.get("initialized_at")
        for _ in range(20):
            try:
                batch = fetch(after=after, page_token=cursor) or []
            except Exception:
                break
            for fill in batch:
                if self.apply_fill(fill):
                    applied += 1
                if fill.get("id"):
                    cursor = str(fill["id"])
            if len(batch) < 100:
                break
        if applied:
            self.save()
        return applied

    # ---- views --------------------------------------------------------
    def _book_view(self, name, positions, now):
        book = self.state["books"][name]
        held = {}
        for p in positions or []:
            if book_for_position(p) == name and abs(_signed_qty(p)) > 0:
                held[_pos_key(p)] = p
        carry = book.setdefault("carry", {})
        changed = False
        for sym in list(carry):
            if sym not in held:
                carry.pop(sym, None)  # closed once: the pre-start basis is gone
                changed = True
        deployed = sum(_signed_value(p) for p in held.values())
        gross = sum(abs(_signed_value(p)) for p in held.values())
        unrealized = 0.0
        for sym, p in held.items():
            u = float(p.get("unrealized_pnl") or 0)
            c = carry.get(sym)
            if c:
                qty, cqty = _signed_qty(p), float(c.get("qty") or 0)
                if cqty and qty * cqty > 0:
                    u -= float(c.get("unrealized") or 0) * min(1.0, abs(qty) / abs(cqty))
            unrealized += u
        cash = float(book["cash"])
        equity = cash + deployed
        start = float(book["starting_equity"])
        total = equity - start
        realized = total - unrealized
        today = _et_day(now)
        if book.get("day") != today:
            book["day"] = today
            book["day_start_equity"] = equity
            book["day_start_realized"] = realized
            changed = True
        day_start = float(book.get("day_start_equity") or start)
        day_pnl = equity - day_start
        view = {
            "name": name,
            "label": LABELS[name],
            "starting_equity": start,
            "equity": equity,
            "cash": cash,
            "deployed": deployed,
            "gross_exposure": gross,
            "realized_pnl": realized,
            "day_realized_pnl": realized - float(book.get("day_start_realized") or 0),
            "unrealized_pnl": unrealized,
            "total_pnl": total,
            "total_pnl_pct": (total / start * 100) if start else 0.0,
            "day_start_equity": day_start,
            "day_pnl": day_pnl,
            "day_pnl_pct": (day_pnl / day_start * 100) if day_start else 0.0,
            "day": book.get("day"),
            "open_positions": len(held),
            "positions": list(held.values()),
            "fills": int(book.get("fills") or 0),
            "fees": float(book.get("fees") or 0),
            "over_allocated": bool(book.get("over_allocated")),
        }
        return view, changed

    def views(self, positions, account=None, now=None):
        """Both books plus a reconciliation against the real Alpaca equity."""
        with self._lock:
            if self.state is None:
                return None
            now = now or datetime.now(timezone.utc)
            out = {}
            changed = False
            for name in BOOKS:
                out[name], c = self._book_view(name, positions, now)
                changed = changed or c
            if changed:
                self.save()
            self._record_history(out, positions, now)
            combined = out["stocks"]["equity"] + out["crypto"]["equity"]
            alpaca = float(account.get("equity") or 0) if account else None
            gap = float(self.state.get("allocation_gap") or 0)
            out["reconciliation"] = {
                "combined_virtual_equity": combined,
                "alpaca_equity": alpaca,
                "drift": None if alpaca is None else combined - alpaca,
                "allocation_gap": gap,
                "unexplained_drift": None if alpaca is None else combined - alpaca - gap,
                "combined_virtual_cash": out["stocks"]["cash"] + out["crypto"]["cash"],
                "alpaca_cash": float(account.get("cash") or 0) if account else None,
                "initialized_at": self.state.get("initialized_at"),
                "alpaca_equity_at_start": self.state.get("alpaca_equity_at_start"),
            }
            return out

    def _record_history(self, views, positions, now):
        """Resolve new fill markers, then write a throttled (or forced) point per book."""
        try:
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            for name in BOOKS:
                view = views[name]
                hist = self.history
                if not hist.is_seeded(name):
                    held = [p for p in positions or [] if book_for_position(p) == name]
                    hist.seed_basis(name, _basis_from_positions(held))
                pending = hist.has_pending(name)
                if pending:
                    hist.resolve_pending(name, view["equity"], now)
                hist.snapshot(name, equity=view["equity"], cash=view["cash"],
                              deployed=view["deployed"], day_pnl=view["day_pnl"],
                              total_pnl=view["total_pnl"], now=now,
                              force=pending or not hist.has_points(name))
        except Exception:
            pass  # the chart must never block the books

    def chart(self, name):
        """Equity curve and trade markers for one book (see equity_history.chart)."""
        with self._lock:
            baseline = None
            if self.state is not None and name in self.state["books"]:
                baseline = float(self.state["books"][name].get("starting_equity") or 0)
        return self.history.chart(name, baseline)

    def refresh(self, broker, account=None, positions=None, now=None):
        """Initialize if needed, pull new fills, and return views()."""
        if account is None:
            account = broker.account() or {}
        if positions is None:
            positions = broker.positions() or []
        if self.state is None:
            self.initialize(account, positions, now)
        self.sync_fills(broker)
        return self.views(positions, account, now)

    # ---- scoping for the engines -------------------------------------
    def scope_account(self, name, account, positions, now=None):
        """The real account dict with equity, cash, P&L, and buying power
        replaced by this book's figures. Buying power and cash never exceed
        what Alpaca really has. Real figures stay under alpaca_* keys.
        """
        account = dict(account or {})
        views = self.views(positions, account, now)
        if not views:
            return account
        view = views[name]
        real_equity = float(account.get("equity") or 0)
        scoped = dict(account)
        scoped["alpaca_equity"] = real_equity
        scoped["alpaca_cash"] = float(account.get("cash") or 0)
        scoped["alpaca_buying_power"] = float(account.get("buying_power") or 0)
        scoped["alpaca_day_pnl"] = float(account.get("day_pnl") or 0)
        scoped["book"] = name
        scoped["equity"] = view["equity"]
        scoped["start_of_day_equity"] = view["day_start_equity"]
        scoped["day_pnl"] = view["day_pnl"]
        scoped["day_pnl_pct"] = view["day_pnl_pct"]
        book_cash = max(view["cash"], 0.0)
        scoped["cash"] = min(float(account.get("cash") or 0), book_cash)
        if name == "crypto":
            scoped["buying_power"] = min(float(account.get("buying_power") or 0), book_cash)
            raw = account.get("non_marginable_buying_power")
            if raw not in (None, ""):
                scoped["non_marginable_buying_power"] = min(float(raw or 0), book_cash)
            else:
                scoped["non_marginable_buying_power"] = scoped["cash"]
        else:
            # Margin buying power scales with the book's share of the account.
            share = max(view["equity"], 0.0) / real_equity if real_equity > 0 else 0.0
            share = min(share, 1.0)
            for key in ("buying_power", "daytrading_buying_power"):
                real = float(account.get(key) or 0)
                scoped[key] = min(real, real * share)
        return scoped


_GUARD = threading.Lock()
_BOOKS = None


def get_books():
    """Process-wide books, or None when VIRTUAL_BOOKS_ENABLED is off."""
    global _BOOKS
    if not enabled():
        return None
    with _GUARD:
        if _BOOKS is None:
            _BOOKS = VirtualBooks(os.getenv("VIRTUAL_BOOKS_FILE", "virtual_books.json"))
        return _BOOKS


def configure_books(path=None, env=None):
    """Point the process books at path (None keeps them in memory). Tests use this."""
    global _BOOKS
    with _GUARD:
        _BOOKS = VirtualBooks(path, env=env)
        return _BOOKS


def books_for(broker):
    """Books for an engine, only when its broker can report real fills.

    Test doubles without fill_activities keep the old single-account sizing,
    which is exactly what the existing strategy tests expect.
    """
    if broker is None or getattr(broker, "fill_activities", None) is None:
        return None
    return get_books()
