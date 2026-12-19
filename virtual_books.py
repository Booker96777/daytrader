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

Profit vaults (one per book):

* Each book trades a fixed base (BOOK_BASE_CAPITAL, default 50000). Every
  closing fill realizes P&L against an average cost basis kept here (net of
  the crypto taker fee). When realized P&L lifts the book's realized trading
  equity (base + realized - already swept) above the base, the excess is moved
  out of trading cash into the book's vault and a sweep row is recorded
  {ts, book, amount, symbol, fill_id, order_id, trade_pnl, vault_after}.
* Unrealized gains are never swept. Losses come out of trading cash and the
  vault never refills it, so after a loss later profits first rebuild the
  base and only the part above it is swept again.
* Sizing, exposure, cash and the daily-loss percent use trading money only
  (scope_account). The view's "equity" is the book total (trading + vault)
  so P&L and the Alpaca reconciliation still add up; "trading_equity" is the
  money the engine may trade.

One-time rebuild (after an Alpaca paper reset):

* Set VIRTUAL_BOOKS_RESET_TOKEN to a new value. On the next refresh, when the
  token differs from the one stored in the books file AND Alpaca answers with
  equity of at least RESET_MIN_FUNDING (90%) of the combined bases, the books
  are rebuilt at their base with empty vaults. The old books, equity history
  and setup P&L files are archived next to the originals as
  <name>.pre-reset-<UTC stamp>.json, the new token is stored, and a row is
  added to state["resets"]. A normal restart keeps the same token and never
  rebuilds. If the account cannot fund the books yet (reset not done, keys not
  updated, Alpaca down) the rebuild waits and reconciliation.reset_pending
  says why.

Nothing here submits an order or changes a stop.
"""
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import config
import equity_history
import notifier

_ET = ZoneInfo("America/New_York")
BOOKS = ("stocks", "crypto")
LABELS = {"stocks": "Stocks", "crypto": "Crypto"}
_FILL_POLL_SECONDS = 5.0
_SEEN_LIMIT = 500
_SWEEP_LIMIT = 500
RECENT_SWEEPS = 10
DEFAULT_BASE_CAPITAL = 50_000.0
RESET_MIN_FUNDING = 0.9
_LEGACY_KEYS = ("STOCK_STARTING_EQUITY", "CRYPTO_STARTING_EQUITY",
                "STOCK_ALLOCATION_PCT", "CRYPTO_ALLOCATION_PCT")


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


def base_capital(env=None):
    """BOOK_BASE_CAPITAL per book (default 50000)."""
    env = os.environ if env is None else env
    value = _num(env.get("BOOK_BASE_CAPITAL"))
    return DEFAULT_BASE_CAPITAL if value is None or value <= 0 else value


def target_bases(env=None):
    """(stock_base, crypto_base, fixed). fixed=False when bases follow equity (pct mode)."""
    env = os.environ if env is None else env
    if any(_num(env.get(k)) is not None for k in _LEGACY_KEYS):
        stock_eq = _num(env.get("STOCK_STARTING_EQUITY"))
        crypto_eq = _num(env.get("CRYPTO_STARTING_EQUITY"))
        if stock_eq is not None and crypto_eq is not None:
            return max(stock_eq, 0.0), max(crypto_eq, 0.0), True
        return None, None, False
    base = base_capital(env)
    return base, base, True


def book_bases(alpaca_equity, env=None):
    """Starting base for each new book.

    Explicit STOCK/CRYPTO_STARTING_EQUITY or *_ALLOCATION_PCT overrides win.
    Otherwise each book gets BOOK_BASE_CAPITAL when the account can fund at
    least RESET_MIN_FUNDING of both bases; when it cannot, the account is split
    evenly so the books never claim much more money than really exists.
    """
    env = os.environ if env is None else env
    if any(_num(env.get(k)) is not None for k in _LEGACY_KEYS):
        return starting_allocation(alpaca_equity, env)
    base = base_capital(env)
    total = max(float(alpaca_equity or 0), 0.0)
    if total >= RESET_MIN_FUNDING * 2 * base:
        return base, base
    return starting_allocation(total, env)


def _iso(when):
    if when is None:
        when = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _account_id(account):
    account = account or {}
    return str(account.get("account_number") or account.get("account_id") or "").strip() or None


def _coin_fee_pct(book):
    if book != "crypto":
        return 0.0
    try:
        return max(float(config.CRYPTO_TAKER_FEE_PCT or 0) / 100.0, 0.0)
    except (TypeError, ValueError):
        return 0.0


def apply_basis(basis, symbol, side, qty, price, fee, book):
    """Update the book's average cost for one fill.

    Returns the realized P&L (net of the sell fee) of the closed part, or None
    when nothing closed or the close has no known basis. Crypto buys pay the
    taker fee in coin, so the basis holds the coin received at the full USD
    cost. Crypto never goes short: an oversized sell just closes the lot.
    """
    side = str(side).lower()
    qty, price, fee = abs(float(qty)), float(price), float(fee or 0.0)
    if qty <= 0 or price <= 0:
        return None
    buy = side == "buy"
    if buy:
        received = qty * (1.0 - _coin_fee_pct(book))
        delta, unit = received, (qty * price / received if received > 0 else price)
    else:
        delta, unit = -qty, price
    cur = basis.get(symbol)
    held = float(cur["qty"]) if cur else 0.0
    if abs(held) < 1e-12:
        if side == "sell":
            return None  # closing something opened before a basis was kept
        basis[symbol] = {"qty": delta, "avg": unit}
        return None
    if held * delta > 0:
        total = held + delta
        cur["avg"] = (float(cur["avg"]) * abs(held) + unit * abs(delta)) / abs(total)
        cur["qty"] = total
        return None
    closing = min(abs(delta), abs(held))
    direction = 1.0 if held > 0 else -1.0
    gross = (unit - float(cur["avg"])) * closing * direction
    pnl = gross - (fee * closing / abs(delta) if delta else 0.0)
    left = held + delta
    if book == "crypto" and left * held < 0:
        left = 0.0
    if abs(left) <= max(1e-9, abs(held) * 1e-6):
        basis.pop(symbol, None)
    elif left * held > 0:
        cur["qty"] = left
    else:  # flipped through zero: the remainder opens the other way
        basis[symbol] = {"qty": left, "avg": unit}
    return pnl


def _market_basis(positions):
    """{symbol: {qty, avg}} priced at market (the split moment)."""
    out = {}
    for p in positions or []:
        qty = _signed_qty(p)
        if abs(qty) <= 0:
            continue
        value = abs(_signed_value(p))
        avg = value / abs(qty) if value else float(p.get("avg_entry") or 0)
        if avg > 0:
            out[_pos_key(p)] = {"qty": qty, "avg": avg}
    return out


def _vault_fields(book, base):
    book.setdefault("base_capital", base)
    book.setdefault("vault", 0.0)
    book.setdefault("swept_total", 0.0)
    book.setdefault("realized_net", 0.0)
    book.setdefault("sweeps", [])
    book.setdefault("unknown_closes", 0)
    if "day_start_trading_equity" not in book:
        book["day_start_trading_equity"] = book.get("day_start_equity", base)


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
    If a fresh lot was opened after that closed trade and the fill belongs to
    the new lot, return the new lot rather than the earlier close's exit reason.
    """
    import setup_pnl
    ledger = setup_pnl.get_ledger()
    klass = "crypto" if book == "crypto" else "stock"
    key = f"{klass}:{symbol}"
    lot = ledger.opens.get(key) or {}
    lot_opened = _parse_time(lot.get("opened_at"))
    stamp = when.timestamp() if when else time.time()
    for trade in reversed(ledger.trades[-200:]):
        if trade.get("symbol") != symbol or trade.get("asset_class") != klass:
            continue
        closed = _parse_time(trade.get("closed_at"))
        if closed is not None and -60 <= stamp - closed.timestamp() <= 900:
            if (lot_opened is not None and lot_opened > closed
                    and stamp >= lot_opened.timestamp() - 60):
                return lot.get("setup"), lot.get("reason") or ""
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
        self.reset_pending = None
        # Last stocks marks from views(): symbol -> price. Used only to value
        # open positions for the profit webhook's stocks_total.
        self._stock_marks = {}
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
            self._migrate()

    def _migrate(self):
        """Give a pre-vault (version 1) file its vault fields. Never resets money."""
        state = self.state
        for name in BOOKS:
            book = state["books"].get(name)
            if not isinstance(book, dict):
                continue
            if "basis" not in book:
                book["basis"] = {}
                state["basis_pending"] = True
            _vault_fields(book, float(book.get("starting_equity") or 0))
        state.setdefault("resets", [])
        state.setdefault("reset_token", None)
        state.setdefault("account_id", None)

    def _seed_legacy_basis(self, positions):
        """Version 1 files kept no cost basis. Rebuild it once from Alpaca's
        avg_entry, moved to the split price for positions carried over."""
        with self._lock:
            if self.state is None or not self.state.get("basis_pending"):
                return
            for name in BOOKS:
                book = self.state["books"][name]
                carry = book.get("carry") or {}
                for p in positions or []:
                    if book_for_position(p) != name:
                        continue
                    qty, key = _signed_qty(p), _pos_key(p)
                    avg = float(p.get("avg_entry") or 0)
                    if abs(qty) <= 0 or avg <= 0 or key in book["basis"]:
                        continue
                    c = carry.get(key)
                    if c and float(c.get("qty") or 0):
                        avg += float(c.get("unrealized") or 0) / float(c["qty"])
                    book["basis"][key] = {"qty": qty, "avg": avg}
            self.state["basis_pending"] = False
            self.save()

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
            stock_start, crypto_start = book_bases(alpaca_equity, self.env)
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
                    "basis": _market_basis(mine),
                }
                _vault_fields(books[name], start)
            self.state = {
                "version": 2,
                "reset_token": self._env_token() or None,
                "account_id": _account_id(account),
                "resets": [],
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

    # ---- one-time rebuild ---------------------------------------------
    def _env_token(self):
        return str(self.env.get("VIRTUAL_BOOKS_RESET_TOKEN") or "").strip()

    def _archive_path(self, path, stamp):
        root, ext = os.path.splitext(path)
        return root + ".pre-reset-" + stamp + (ext or ".json")

    def _reset_setup_pnl(self, stamp, held):
        """Archive the per-setup P&L file and start it fresh. Patched in tests."""
        import setup_pnl
        return setup_pnl.reset_ledger(stamp, keep=held)

    def maybe_reset(self, account, positions, now=None):
        """Rebuild both books once when VIRTUAL_BOOKS_RESET_TOKEN changes.

        Returns True only on the refresh that rebuilt. Waits (reset_pending)
        while Alpaca cannot fund the books, so a token set too early, rotated
        keys, or an Alpaca outage never burns the token on the old account.
        """
        token = self._env_token()
        if not token:
            self.reset_pending = None
            return False
        with self._lock:
            if self.state is None or token == self.state.get("reset_token"):
                self.reset_pending = None
                return False
            now = now or datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            equity = float((account or {}).get("equity") or 0)
            stock_base, crypto_base, fixed = target_bases(self.env)
            need = (stock_base + crypto_base) * RESET_MIN_FUNDING if fixed else 0.0
            if equity <= 0 or equity < need:
                self.reset_pending = {
                    "token": token, "alpaca_equity": equity, "needed": round(need, 2),
                    "reason": ("Alpaca did not report equity" if equity <= 0 else
                               "Alpaca equity %.2f USD is below the %.2f USD needed to fund "
                               "both books; waiting for the account reset" % (equity, need)),
                }
                return False
            stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            old = self.state
            archived = {}
            if self.path:
                try:
                    target = self._archive_path(self.path, stamp)
                    with open(target, "w") as handle:
                        json.dump(old, handle)
                    archived["books"] = target
                except OSError:
                    pass
            try:
                archived["equity_history"] = self.history.reset(stamp, now)
            except Exception:
                pass
            held = set()
            for p in positions or []:
                if abs(_signed_qty(p)) > 0:
                    klass = "crypto" if book_for_position(p) == "crypto" else "stock"
                    held.add(klass + ":" + _pos_key(p))
            try:
                archived["setup_pnl"] = self._reset_setup_pnl(stamp, held)
            except Exception:
                pass
            previous = {
                name: {"base_capital": float(b.get("base_capital") or b.get("starting_equity") or 0),
                       "cash": float(b.get("cash") or 0), "vault": float(b.get("vault") or 0)}
                for name, b in (old.get("books") or {}).items()}
            self.state = None
            self.initialize(account, positions, now)
            self.state["resets"] = list(old.get("resets") or [])[-19:] + [{
                "ts": _iso(now), "token": token, "alpaca_equity": equity,
                "account_id": _account_id(account),
                "previous_account_id": old.get("account_id"),
                "previous_initialized_at": old.get("initialized_at"),
                "previous_books": previous, "archived": archived,
                "open_positions_carried": len(held),
            }]
            self.save()
            self.reset_pending = None
            self._last_poll = 0.0
            try:
                from agent import log
                log("books_reset", token=token, alpaca_equity=round(equity, 2),
                    stocks=self.state["books"]["stocks"]["starting_equity"],
                    crypto=self.state["books"]["crypto"]["starting_equity"])
            except Exception:
                pass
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
            symbol = (config.normalize_crypto_symbol(fill.get("symbol")) if name == "crypto"
                      else str(fill.get("symbol") or "").upper())
            _vault_fields(book, float(book.get("starting_equity") or 0))
            basis = book.setdefault("basis", {})
            known = symbol in basis
            pnl = apply_basis(basis, symbol, side, qty, price, fee, name)
            if pnl is None and side == "sell" and not known:
                book["unknown_closes"] = int(book.get("unknown_closes") or 0) + 1
            if pnl is not None:
                book["realized_net"] = float(book["realized_net"]) + pnl
                row = self._sweep(name, book, symbol, pnl, fill, when)
                if row is not None and name == "stocks":
                    self._notify_sweep(row, symbol, price)
            if name == "stocks":
                self._stock_marks[symbol] = price
            if fid:
                self.state["seen"].append(fid)
                self.state["seen"] = self.state["seen"][-_SEEN_LIMIT:]
                self.state["fill_cursor"] = fid
            try:
                self._record_marker(name, fid, fill, side, qty, price, fee, when)
            except Exception:
                pass  # the chart must never block the books
            return True

    def _sweep(self, name, book, symbol, pnl, fill, when):
        """Move realized profit above the base into the vault. Returns the row or None."""
        excess = float(book["realized_net"]) - float(book["swept_total"])
        amount = math.floor(excess * 100 + 1e-6) / 100.0
        if amount < 0.01:
            return None
        book["cash"] = float(book["cash"]) - amount
        book["vault"] = round(float(book["vault"]) + amount, 2)
        book["swept_total"] = round(float(book["swept_total"]) + amount, 2)
        base = float(book["base_capital"])
        row = {"ts": _iso(when), "book": name, "amount": round(amount, 2), "symbol": symbol,
               "fill_id": str(fill.get("id") or "") or None, "order_id": fill.get("order_id"),
               "side": str(fill.get("side") or "").lower(), "trade_pnl": round(pnl, 2),
               "vault_after": book["vault"],
               "realized_trading_equity": round(base + float(book["realized_net"]) - book["swept_total"], 2)}
        book["sweeps"].append(row)
        book["sweeps"] = book["sweeps"][-_SWEEP_LIMIT:]
        return row

    def _notify_sweep(self, row, symbol, price):
        """Send the profit-taken webhook for a new stock sweep. Never raises."""
        try:
            if not notifier.enabled():
                return
            book = self.state["books"]["stocks"]
            marks = dict(self._stock_marks)
            marks[symbol] = price
            deployed = 0.0
            for sym, lot in (book.get("basis") or {}).items():
                try:
                    qty = float(lot.get("qty") or 0)
                    mark = float(marks.get(sym) or lot.get("avg") or 0)
                except (TypeError, ValueError, AttributeError):
                    continue
                deployed += qty * mark
            total = float(book["cash"]) + deployed + float(book.get("vault") or 0)
            notifier.notify_profit_sweep("stocks", row, stocks_total=total)
        except Exception:
            pass  # the alert must never block the books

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
        if name == "stocks":
            for p in held.values():
                try:
                    q = abs(_signed_qty(p))
                    mv = abs(_signed_value(p))
                    if q > 0 and mv > 0:
                        self._stock_marks[_pos_key(p)] = mv / q
                except Exception:
                    pass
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
        start = float(book["starting_equity"])
        _vault_fields(book, start)
        cash = float(book["cash"])
        trading_equity = cash + deployed
        vault = float(book.get("vault") or 0)
        equity = trading_equity + vault
        base = float(book.get("base_capital") or start)
        total = equity - start
        realized = total - unrealized
        today = _et_day(now)
        if book.get("day") != today:
            book["day"] = today
            book["day_start_equity"] = equity
            book["day_start_trading_equity"] = trading_equity
            book["day_start_realized"] = realized
            changed = True
        day_start = float(book.get("day_start_equity") or start)
        trading_day_start = float(book.get("day_start_trading_equity") or day_start)
        day_pnl = equity - day_start
        sweeps = book.get("sweeps") or []
        view = {
            "name": name,
            "label": LABELS[name],
            "starting_equity": start,
            "base_capital": base,
            "equity": equity,
            "total": equity,
            "trading_equity": trading_equity,
            "trading_cash": cash,
            "vault_balance": vault,
            "swept_total": float(book.get("swept_total") or 0),
            "sweep_count": len(sweeps),
            "recent_sweeps": list(reversed(sweeps[-RECENT_SWEEPS:])),
            "realized_trading_equity": base + float(book.get("realized_net") or 0)
                                       - float(book.get("swept_total") or 0),
            "trading_day_start_equity": trading_day_start,
            "trading_day_pnl_pct": (day_pnl / trading_day_start * 100) if trading_day_start else 0.0,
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
            out["combined"] = {
                key: out["stocks"][key] + out["crypto"][key]
                for key in ("base_capital", "trading_equity", "vault_balance", "total",
                            "cash", "deployed", "total_pnl", "day_pnl", "swept_total")}
            current_id = _account_id(account)
            stored_id = self.state.get("account_id")
            resets = self.state.get("resets") or []
            out["reconciliation"] = {
                "combined_trading_equity": out["combined"]["trading_equity"],
                "combined_vault": out["combined"]["vault_balance"],
                "account_id": current_id,
                "account_changed": bool(current_id and stored_id and current_id != stored_id),
                "reset_pending": self.reset_pending,
                "last_reset": resets[-1] if resets else None,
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
                    hist.resolve_pending(name, view["trading_equity"], now)
                hist.snapshot(name, equity=view["trading_equity"], cash=view["cash"],
                              deployed=view["deployed"], day_pnl=view["day_pnl"],
                              total_pnl=view["total_pnl"], now=now,
                              force=pending or not hist.has_points(name),
                              vault=view["vault_balance"])
        except Exception:
            pass  # the chart must never block the books

    def chart(self, name):
        """Equity curve and trade markers for one book (see equity_history.chart)."""
        with self._lock:
            baseline = None
            if self.state is not None and name in self.state["books"]:
                book = self.state["books"][name]
                baseline = float(book.get("base_capital") or book.get("starting_equity") or 0)
        return self.history.chart(name, baseline)

    def refresh(self, broker, account=None, positions=None, now=None):
        """Initialize if needed, pull new fills, and return views()."""
        if account is None:
            account = broker.account() or {}
        if positions is None:
            positions = broker.positions() or []
        if self.state is not None:
            self.maybe_reset(account, positions, now)
        if self.state is None:
            self.initialize(account, positions, now)
        self._seed_legacy_basis(positions)
        self.sync_fills(broker)
        self.maybe_allocate_all_to_stocks(positions, now)
        return self.views(positions, account, now)

    # ---- one-time move of the crypto allocation into Stocks -------------
    def _full_stocks_token(self):
        return str(self.env.get("STOCKS_FULL_ALLOCATION_TOKEN") or "").strip()

    def _repair_realized_after_allocation(self):
        """One-time fix for an allocation applied with realized_net shifted too far.

        The first version lowered realized_net by the whole crypto base, which
        left realized trading equity at the old $50k base. Recompute it from the
        recorded pre-allocation books so profit sweeps only above the new base.
        """
        if self.state.get("stocks_full_allocation_realized_fixed"):
            return False
        rows = self.state.get("reallocations") or []
        if not rows:
            return False
        row = rows[-1]
        before = (row.get("before") or {}).get("stocks") or {}
        stocks = self.state["books"]["stocks"]
        transfer_cash = float(row.get("transferred") or 0)
        old_base = float(before.get("base_capital") or before.get("starting_equity") or 0)
        old_realized_net = float(before.get("realized_net") or 0)
        swept = float(stocks.get("swept_total") or 0)
        new_base = float(stocks.get("base_capital") or 0)
        target = old_base + old_realized_net - swept + transfer_cash
        stocks["realized_net"] = swept + target - new_base
        self.state["stocks_full_allocation_realized_fixed"] = True
        self.save()
        return True

    def maybe_allocate_all_to_stocks(self, positions, now=None):
        """Move the disabled crypto book's money into Stocks, once per token.

        Runs when STOCKS_FULL_ALLOCATION_TOKEN is set to a value not yet applied
        and crypto is off (CRYPTO_ENABLED=false). Waits while any crypto
        position is still open. Stocks keeps its Profit Vault and its P&L: the
        starting equity, day anchors, and stored chart points all move up by the
        amount transferred, so the transfer never shows up as profit or loss.
        The Stocks base becomes the whole account base (both old bases), so
        realized profit is only swept to the vault above that new base.
        """
        token = self._full_stocks_token()
        if not token or _flag(self.env.get("CRYPTO_ENABLED"), True):
            return False
        with self._lock:
            if self.state is None:
                return False
            if self.state.get("stocks_full_allocation_token") == token:
                return self._repair_realized_after_allocation()
            books = self.state["books"]
            stocks, crypto = books["stocks"], books["crypto"]
            if any(book_for_position(p) == "crypto" and abs(_signed_qty(p)) > 0 for p in positions or []):
                return False
            now = now or datetime.now(timezone.utc)
            transfer_cash = float(crypto.get("cash") or 0)
            transfer_vault = float(crypto.get("vault") or 0)
            transfer = transfer_cash + transfer_vault
            old_base = float(stocks.get("base_capital") or stocks.get("starting_equity") or 0)
            crypto_base = float(crypto.get("base_capital") or crypto.get("starting_equity") or 0)
            new_base = old_base + crypto_base
            before = {name: {k: books[name].get(k) for k in
                             ("starting_equity", "base_capital", "cash", "vault", "realized_net")}
                      for name in BOOKS}
            stocks["cash"] = float(stocks.get("cash") or 0) + transfer_cash
            stocks["vault"] = round(float(stocks.get("vault") or 0) + transfer_vault, 2)
            stocks["starting_equity"] = float(stocks.get("starting_equity") or 0) + transfer
            if stocks.get("day_start_equity") is not None:
                stocks["day_start_equity"] = float(stocks["day_start_equity"]) + transfer
            if stocks.get("day_start_trading_equity") is not None:
                stocks["day_start_trading_equity"] = float(stocks["day_start_trading_equity"]) + transfer_cash
            stocks["base_capital"] = new_base
            # Sweep only realized profit above the new base: realized trading
            # equity is base + realized_net - swept_total, so shift realized_net
            # by the base increase to keep it equal to the actual trading money.
            # Target: realized trading equity = the stocks realized trading money
            # plus the crypto trading money moved over.
            old_realized_trading = old_base + float(stocks.get("realized_net") or 0) \
                - float(stocks.get("swept_total") or 0)
            target_realized_trading = old_realized_trading + transfer_cash
            stocks["realized_net"] = float(stocks.get("swept_total") or 0) + target_realized_trading - new_base
            for key in ("cash", "vault", "starting_equity", "base_capital", "realized_net",
                        "swept_total", "day_start_equity", "day_start_trading_equity", "opening_deployed"):
                if key in crypto or key in ("cash", "starting_equity", "base_capital"):
                    crypto[key] = 0.0
            # allocation_gap is left alone: the combined equity is unchanged, so
            # drift against Alpaca stays the same.
            self.state["stocks_full_allocation_token"] = token
            self.state.setdefault("reallocations", []).append({
                "ts": _iso(now), "token": token, "transferred": round(transfer, 2),
                "stocks_base": new_base, "before": before})
            try:
                hist = self.history.books.get("stocks")
                if hist:
                    for point in hist.get("points") or []:
                        for key in ("equity", "cash"):
                            if point.get(key) is not None:
                                point[key] = round(float(point[key]) + transfer_cash, 2)
                        if point.get("total") is not None:
                            point["total"] = round(float(point["total"]) + transfer, 2)
                    for marker in hist.get("markers") or []:
                        if marker.get("equity") is not None:
                            marker["equity"] = round(float(marker["equity"]) + transfer_cash, 2)
                    self.history.save()
            except Exception:
                pass
            self.save()
            try:
                from agent import log
                log("books_reallocated", token=token, transferred=round(transfer, 2), stocks_base=new_base)
            except Exception:
                pass
            return True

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
        # Trading money only: the vault never sizes a trade or sets a limit.
        scoped["equity"] = view["trading_equity"]
        scoped["vault_balance"] = view["vault_balance"]
        scoped["start_of_day_equity"] = view["trading_day_start_equity"]
        scoped["day_pnl"] = view["day_pnl"]
        scoped["day_pnl_pct"] = view["trading_day_pnl_pct"]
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
            share = max(view["trading_equity"], 0.0) / real_equity if real_equity > 0 else 0.0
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
