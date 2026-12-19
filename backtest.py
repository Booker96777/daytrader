"""Replay historical bars through the live setup logic.

Stocks use market.signals_for. Crypto uses crypto_market.signals_for and the
same ATR stop, target, and ratchet_stop trail as the 24/7 engine. Sizing goes
through shares_for and crypto_qty_for. This module does not submit orders and
does not read LIVE_TRADING.

Injected bars (the `bars` argument, or `--bars`) never touch the network.
Omit them and the CLI pulls Alpaca with the same bar requests as the live
snapshot: 1-minute stocks, CRYPTO_BAR_MINUTES crypto.

    python backtest.py --mode both --days 30
    python backtest.py --mode stocks --symbols SPY,QQQ --stock-slippage-pct 0.02
    python backtest.py --mode crypto --days 14 --json bt.json --csv bt.csv
    python backtest.py --mode stocks --bars session.json

Frozen out-of-sample slice: pick the window once, keep it out of every tuning or
grid run with --exclude-oos, and evaluate it only at the end with --oos-only.

    python backtest.py --mode stocks --days 60 --exclude-oos --oos-start 2026-12-01 --oos-end 2026-12-10
    python backtest.py --mode stocks --days 60 --oos-only --oos-start 2026-12-01 --oos-end 2026-12-10
"""
import argparse
import csv
import heapq
import json
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import config
import crypto_market
import market
from crypto_risk import crypto_qty_for, quantize_qty
from risk import shares_for
from setup_pnl import group_stats, max_drawdown_from_equity

ET = ZoneInfo("America/New_York")
RTH_OPEN = time(9, 30)

# Frozen out-of-sample window (inclusive ET session dates, "YYYY-MM-DD").
# Leave both None until a window is chosen; --oos-start/--oos-end override them.
# Tuning and parameter grids should run with --exclude-oos so this slice stays
# untouched, then score it once with --oos-only.
FROZEN_OOS_START = None
FROZEN_OOS_END = None

ZERO_STOCK_SLIPPAGE_WARNING = (
    "stock_slippage_pct is 0: stock fills assume no slippage, so results are optimistic. "
    "Re-run with --stock-slippage-pct above 0 before trusting them."
)


def resolve_costs(overrides=None):
    """Stock commission defaults to $0. Crypto fee and spread default to the live book.

    `crypto_fee_pct` is the taker fee on each side. `crypto_spread_pct` is the
    full round-trip spread, charged half on the entry and half on the exit.
    Together with the 0.25% default fee that is about 0.60% round trip.
    An explicit 0 is kept. None means "use the live setting".
    """
    raw = dict(overrides or {})
    fee = raw.get("crypto_fee_pct", None)
    spread = raw.get("crypto_spread_pct", None)
    if fee is None:
        fee = config.CRYPTO_TAKER_FEE_PCT
    if spread is None:
        spread = config.CRYPTO_SPREAD_BUFFER_PCT
    return {
        "stock_commission_per_share": float(raw.get("stock_commission_per_share") or 0),
        "stock_slippage_pct": float(raw.get("stock_slippage_pct") or 0),
        "crypto_fee_pct": float(fee),
        "crypto_spread_pct": float(spread),
    }


def crypto_round_trip_pct(costs):
    """Taker fee each side plus the full spread, in percent."""
    return 2 * float(costs["crypto_fee_pct"]) + float(costs["crypto_spread_pct"])


def fill_price(price, side, asset_class, costs, opening):
    """Adverse fill. Long entries and short exits pay up; the other two receive less.

    Crypto slippage is half the configured round-trip spread on each fill.
    """
    if asset_class == "crypto":
        slip = float(costs["crypto_spread_pct"]) / 2.0
    else:
        slip = float(costs["stock_slippage_pct"])
    slip = slip / 100.0
    pay_up = bool(opening) if side == "long" else not opening
    factor = (1 + slip) if pay_up else (1 - slip)
    return float(price) * factor


def fee_dollars(price, qty, asset_class, costs):
    """Commission or taker fee for one fill. Stocks are per share; crypto is percent."""
    qty = abs(float(qty))
    if qty <= 0:
        return 0.0
    if asset_class == "crypto":
        return abs(float(price)) * qty * float(costs["crypto_fee_pct"]) / 100.0
    return qty * float(costs["stock_commission_per_share"])


def resolve_exit(side, bar, stop, target):
    """Stop, target, or neither. When a bar trades through both, the stop fills.

    A gap through the stop or the target fills at the open. Pass target=None
    for trailed positions that do not exit at a fixed target.
    """
    opened = float(bar["o"])
    high = float(bar["h"])
    low = float(bar["l"])
    stop = float(stop)
    target = None if target is None else float(target)
    if side == "long":
        if opened <= stop:
            return "stop", opened
        if target is not None and opened >= target:
            return "target", opened
        if low <= stop:
            return "stop", stop
        if target is not None and high >= target:
            return "target", target
        return None, None
    if opened >= stop:
        return "stop", opened
    if target is not None and opened <= target:
        return "target", opened
    if high >= stop:
        return "stop", stop
    if target is not None and low <= target:
        return "target", target
    return None, None


def exit_is_ambiguous(side, bar, stop, target):
    """True when one bar trades through both the stop and the target.

    The bar does not say which level came first, so resolve_exit assumes the
    stop (conservative). A bar that opens past the stop or the target is not
    ambiguous: the open settles the exit before any intrabar move. Trailed
    positions (target=None) have no target to conflict with.
    """
    if target is None:
        return False
    opened = float(bar["o"])
    high = float(bar["h"])
    low = float(bar["l"])
    stop = float(stop)
    target = float(target)
    if side == "long":
        if opened <= stop or opened >= target:
            return False
        return low <= stop and high >= target
    if opened >= stop or opened <= target:
        return False
    return high >= stop and low <= target


def _aware(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("bar timestamps must be timezone-aware")
        return value
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return parsed


def _symbol_key(symbol):
    text = str(symbol or "").strip()
    if config.is_crypto_symbol(text):
        return config.normalize_crypto_symbol(text)
    return text.upper()


def normalize_bars(raw):
    """Copy injected or fetched bars into timezone-aware t/o/h/l/c/v rows."""
    out = {}
    for symbol, rows in (raw or {}).items():
        key = _symbol_key(symbol)
        cleaned = []
        for row in rows or []:
            cleaned.append({
                "t": _aware(row["t"]),
                "o": float(row["o"]),
                "h": float(row["h"]),
                "l": float(row["l"]),
                "c": float(row["c"]),
                "v": float(row.get("v") or 0),
            })
        cleaned.sort(key=lambda bar: bar["t"])
        if cleaned:
            out.setdefault(key, []).extend(cleaned)
    for key, rows in out.items():
        rows.sort(key=lambda bar: bar["t"])
    return out


def fetch_history(mode, symbols, days, broker=None):
    """Alpaca history for the symbols. Tests pass a broker double; the CLI does not."""
    if broker is None:
        from broker import Broker
        broker = Broker()
    out = {}
    stock, crypto = [], []
    for symbol in symbols or []:
        if config.is_crypto_symbol(symbol):
            crypto.append(config.normalize_crypto_symbol(symbol))
        else:
            stock.append(str(symbol).upper())
    if mode != "crypto" and stock:
        out.update(broker.historical_stock_bars(stock, days=days, minutes=1))
    if mode != "stocks" and crypto:
        minutes = int(config.CRYPTO_BAR_MINUTES or 15)
        out.update(broker.historical_crypto_bars(crypto, days=days, minutes=minutes))
    return out


def _public_trade(trade):
    out = dict(trade)
    for key in ("entry_time", "exit_time"):
        value = out.get(key)
        if isinstance(value, datetime):
            out[key] = value.isoformat()
    return out


def _oos_date(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.astimezone(ET).date() if value.tzinfo else value.date()
    if hasattr(value, "isoformat") and not isinstance(value, str):
        return value
    return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()


def split_frozen_oos(bars, oos_start=None, oos_end=None):
    """Split symbol -> bars into (tuning_bars, oos_bars) by ET session date.

    The frozen window runs from oos_start through oos_end, inclusive. Either
    bound may be None for an open end. Dates default to FROZEN_OOS_START and
    FROZEN_OOS_END. Tune on the first part only; score the second part once,
    after tuning is finished.
    """
    start = _oos_date(FROZEN_OOS_START if oos_start is None else oos_start)
    end = _oos_date(FROZEN_OOS_END if oos_end is None else oos_end)
    if start is None and end is None:
        raise ValueError("frozen OOS window needs oos_start and/or oos_end")
    if start is not None and end is not None and start > end:
        raise ValueError("oos_start must not be after oos_end")
    tuning, oos = {}, {}
    for symbol, rows in normalize_bars(bars).items():
        for row in rows:
            day = row["t"].astimezone(ET).date()
            inside = (start is None or day >= start) and (end is None or day <= end)
            (oos if inside else tuning).setdefault(symbol, []).append(row)
    return tuning, oos


def _trade_metrics(trades):
    stats = group_stats(trades)["overall"]
    return {
        "trades": int(stats.get("trades") or 0),
        "net_pnl": round(float(stats.get("net_pnl") or 0), 2),
        "profit_factor": stats.get("profit_factor"),
        "expectancy": round(float(stats.get("expectancy") or 0), 2),
    }


def without_best_trade(trades):
    """Metrics with the single largest winning trade (pnl > 0) removed.

    best_trade_share_pct is that trade's share of total net P&L when net P&L is
    positive, else None. With no winning trade nothing is removed.
    """
    trades = list(trades or [])
    total_net = sum(float(t.get("pnl") or 0) for t in trades)
    winners = [i for i, t in enumerate(trades) if float(t.get("pnl") or 0) > 0]
    best_pnl = None
    kept = trades
    if winners:
        best_index = max(winners, key=lambda i: float(trades[i].get("pnl") or 0))
        best_pnl = float(trades[best_index].get("pnl") or 0)
        kept = trades[:best_index] + trades[best_index + 1:]
    out = _trade_metrics(kept)
    out["removed"] = best_pnl is not None
    out["best_trade_pnl"] = None if best_pnl is None else round(best_pnl, 2)
    out["best_trade_share_pct"] = (
        round(best_pnl / total_net * 100, 1) if best_pnl is not None and total_net > 0 else None)
    return out


def render_table(report):
    """Text table: overall, each asset class, then each setup within a class."""
    costs = report.get("costs") or {}
    overall = report.get("overall") or {}
    lines = [
        f"Backtest {report.get('mode', 'both')}  "
        f"{overall.get('trades', 0)} closed trades  "
        f"start ${float(report.get('start_equity') or 0):,.0f}  "
        f"end ${float(report.get('ending_equity') or 0):,.2f}",
        "costs: stocks ${commission:.4f}/share + {slip:.4f}% slippage/side; "
        "crypto {fee:.3f}% fee/side + {spread:.3f}% spread "
        "({trip:.3f}% round trip)".format(
            commission=float(costs.get("stock_commission_per_share") or 0),
            slip=float(costs.get("stock_slippage_pct") or 0),
            fee=float(costs.get("crypto_fee_pct") or 0),
            spread=float(costs.get("crypto_spread_pct") or 0),
            trip=crypto_round_trip_pct(costs) if costs else 0,
        ),
    ]
    header = (f"{'setup':<16} {'class':<7} {'trades':>6} {'win%':>7} {'avg win':>10} "
              f"{'avg loss':>10} {'avg R':>7} {'PF':>6} {'expect':>10} {'net P&L':>12} {'max DD':>10}")
    lines.append(header)
    lines.append("-" * len(header))

    def row(name, klass, stats):
        pf = stats.get("profit_factor")
        pf_text = "inf" if pf is None else f"{pf:.2f}"
        net = float(stats.get("net_pnl") or 0)
        return (f"{name:<16} {klass:<7} {int(stats.get('trades') or 0):>6} "
                f"{float(stats.get('win_rate') or 0):>6.1f}% "
                f"{float(stats.get('avg_win') or 0):>10.2f} "
                f"{float(stats.get('avg_loss') or 0):>10.2f} "
                f"{float(stats.get('avg_r') or 0):>7.2f} "
                f"{pf_text:>6} {float(stats.get('expectancy') or 0):>10.2f} "
                f"{net:>12.2f} {float(stats.get('max_drawdown') or 0):>10.2f}")

    lines.append(row("overall", "all", overall))
    for klass, stats in (report.get("by_asset_class") or {}).items():
        lines.append(row(klass, klass, stats))
    for stats in report.get("by_setup") or []:
        lines.append(row(str(stats.get("setup") or ""), str(stats.get("asset_class") or ""), stats))
    if not overall.get("trades"):
        lines.append("(no closed trades)")
    if "ambiguous_exits" in report:
        lines.append(f"ambiguous exits (bar touched stop and target, stop assumed): "
                     f"{int(report.get('ambiguous_exits') or 0)}")
    wbt = report.get("without_best_trade")
    if wbt:
        pf = wbt.get("profit_factor")
        pf_text = "inf" if pf is None else f"{pf:.2f}"
        best = wbt.get("best_trade_pnl")
        share = wbt.get("best_trade_share_pct")
        best_text = "none" if best is None else f"{best:,.2f}"
        share_text = "n/a" if share is None else f"{share:.1f}% of net"
        lines.append(
            f"without best trade: best {best_text} ({share_text})  "
            f"trades {int(wbt.get('trades') or 0)}  net P&L {float(wbt.get('net_pnl') or 0):,.2f}  "
            f"PF {pf_text}  expectancy {float(wbt.get('expectancy') or 0):,.2f}")
    oos = report.get("oos")
    if oos:
        lines.append(f"out-of-sample slice: {oos.get('selection')} "
                     f"{oos.get('start') or '...'} to {oos.get('end') or '...'}")
    for warning in report.get("warnings") or []:
        lines.append(f"WARNING: {warning}")
    return "\n".join(lines)


def _write_json(path, report):
    payload = dict(report)
    payload["trades"] = [_public_trade(t) for t in report.get("trades") or []]
    with open(path, "w") as handle:
        json.dump(payload, handle, indent=2, default=str)
        handle.write("\n")


def _write_csv(path, trades):
    fields = ["setup", "asset_class", "symbol", "side", "qty", "entry", "exit",
              "entry_time", "exit_time", "pnl", "gross_pnl", "fees", "r_multiple",
              "exit_reason", "quality"]
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for trade in trades or []:
            writer.writerow(_public_trade(trade))


class Backtester:
    """Walk bars forward. Signal on the close, fill on the next bar's open."""

    def __init__(self, bars=None, mode="both", symbols=None, days=30, equity=100_000,
                 costs=None, fetcher=None, stock_params=None, crypto_params=None, oos=None):
        if mode not in ("stocks", "crypto", "both"):
            raise ValueError("mode must be stocks, crypto, or both")
        self.injected = None if bars is None else normalize_bars(bars)
        self.mode = mode
        self.symbols = [_symbol_key(s) for s in symbols] if symbols else None
        self.days = int(days)
        self.start_equity = float(equity)
        self.costs = resolve_costs(costs)
        self.fetcher = fetcher
        self._stock_params = stock_params
        self._crypto_params = crypto_params
        self.oos = oos

    def run(self):
        self.series, self.klass = self._load()
        self.open = {}
        self.pending = {}
        self.trades = []
        self.equity_points = []
        self.halts = []
        self.realized = 0.0
        self.cash = self.start_equity
        self.day = None
        self.day_start_equity = self.start_equity
        self.stock_trades = 0
        self.crypto_trades = 0
        self.stock_halted = False
        self.crypto_halted = False
        self.stock_realized_today = 0.0
        self.crypto_realized_today = 0.0
        self.crypto_basis = {}
        self.cooldowns = {}
        self._walk()
        ending = self.equity_points[-1] if self.equity_points else self._equity()
        drawdown = max_drawdown_from_equity(self.equity_points) if self.equity_points else 0.0
        grouped = group_stats(self.trades, equity_drawdown=drawdown)
        return {
            "mode": self.mode,
            "start_equity": self.start_equity,
            "ending_equity": ending,
            "costs": dict(self.costs),
            "trades": [_public_trade(t) for t in self.trades],
            "open_positions": len(self.open),
            "halts": list(self.halts),
            **grouped,
            "ambiguous_exits": sum(1 for t in self.trades if t.get("ambiguous")),
            "without_best_trade": without_best_trade(self.trades),
            "warnings": self._warnings(),
            "oos": dict(self.oos) if self.oos else None,
        }

    def _warnings(self):
        warnings = []
        has_stocks = self.mode in ("stocks", "both") and any(
            asset == "stock" for asset in self.klass.values())
        if has_stocks and float(self.costs.get("stock_slippage_pct") or 0) == 0:
            warnings.append(ZERO_STOCK_SLIPPAGE_WARNING)
        return warnings

    def _stock_params_now(self):
        if self._stock_params is not None:
            return self._stock_params
        return dict(config.SIGNALS)

    def _crypto_params_now(self):
        if self._crypto_params is not None:
            return self._crypto_params
        return config.crypto_signal_params()

    def _wanted(self):
        if self.symbols:
            return list(self.symbols)
        if self.mode == "stocks":
            return [s.upper() for s in config.WATCHLIST]
        if self.mode == "crypto":
            return list(config.CRYPTO_WATCHLIST)
        return [s.upper() for s in config.WATCHLIST] + list(config.CRYPTO_WATCHLIST)

    def _classify(self, symbol):
        crypto = config.is_crypto_symbol(symbol)
        if self.mode == "stocks":
            return None if crypto else "stock"
        if self.mode == "crypto":
            return "crypto" if crypto else None
        return "crypto" if crypto else "stock"

    def _load(self):
        if self.injected is not None:
            raw = self.injected
        else:
            fetcher = self.fetcher or fetch_history
            raw = normalize_bars(fetcher(self.mode, self._wanted(), self.days))
        wanted = set(self.symbols) if self.symbols else None
        series, klass = {}, {}
        for symbol, rows in raw.items():
            asset = self._classify(symbol)
            if asset is None:
                continue
            if wanted is not None and symbol not in wanted:
                continue
            series[symbol] = rows
            klass[symbol] = asset
        return series, klass

    def _walk(self):
        heap = []
        for symbol, rows in self.series.items():
            heapq.heappush(heap, (rows[0]["t"], symbol, 0))
        while heap:
            stamp, symbol, idx = heapq.heappop(heap)
            batch = [(symbol, idx)]
            while heap and heap[0][0] == stamp:
                _stamp, nxt, nxt_idx = heapq.heappop(heap)
                batch.append((nxt, nxt_idx))
            self._on_bars(stamp, batch)
            for sym, index in batch:
                rows = self.series[sym]
                if index + 1 < len(rows):
                    heapq.heappush(heap, (rows[index + 1]["t"], sym, index + 1))

    def _on_bars(self, stamp, batch):
        self._roll_day(stamp)
        ordered = sorted(batch, key=lambda item: -float((self.pending.get(item[0]) or {}).get("score") or 0))
        by_symbol = {}
        for symbol, idx in ordered:
            bar = self.series[symbol][idx]
            by_symbol[symbol] = (idx, bar)
            self._on_symbol(symbol, bar, stamp)
        self._enforce_halts(stamp, by_symbol)
        self._enforce_eod(stamp, by_symbol)
        self.equity_points.append(self._equity())
        self._queue_entries(stamp, by_symbol)

    def _on_symbol(self, symbol, bar, stamp):
        pending = self.pending.pop(symbol, None)
        if symbol not in self.open and pending is not None:
            self._open_from_pending(symbol, pending, bar, stamp)
        pos = self.open.get(symbol)
        if pos is not None:
            self._manage(pos, bar, stamp)

    def _roll_day(self, stamp):
        day = stamp.astimezone(ET).date()
        if day == self.day:
            return
        if self.day is not None:
            self._flatten_asset("stock", stamp, "eod")
        self.day = day
        self.stock_trades = 0
        self.crypto_trades = 0
        self.stock_halted = False
        self.crypto_halted = False
        self.stock_realized_today = 0.0
        self.crypto_realized_today = 0.0
        self.crypto_basis = {}
        for symbol, pos in self.open.items():
            if pos["asset_class"] != "crypto":
                continue
            last = float(pos.get("last", pos["entry"]))
            self.crypto_basis[symbol] = (last - pos["entry"]) * pos["qty"]
        self.day_start_equity = self._equity()

    def _manage(self, pos, bar, stamp):
        trail_or = bool(pos.get("trail_or_break"))
        target = None if trail_or else pos["target"]
        reason, raw = resolve_exit(pos["side"], bar, pos["stop"], target)
        ambiguous = bool(reason) and exit_is_ambiguous(pos["side"], bar, pos["stop"], target)
        if reason:
            if reason == "stop":
                if (pos["asset_class"] == "crypto"
                        and float(pos["stop"]) > float(pos["initial_stop"]) + 1e-9):
                    reason = "trail"
                elif trail_or:
                    tighter = (
                        float(pos["stop"]) > float(pos["initial_stop"]) + 1e-9
                        if pos["side"] == "long"
                        else float(pos["stop"]) < float(pos["initial_stop"]) - 1e-9
                    )
                    if tighter:
                        reason = "trail"
            self._close(pos, raw, reason, stamp, ambiguous=ambiguous)
            return
        if pos["asset_class"] == "crypto" and pos["side"] == "long":
            plan = pos["plan"]
            crypto_market.ratchet_stop(plan, float(bar["h"]), arm_pct=float(config.CRYPTO_TRAIL_ARM_PCT or 0))
            pos["stop"] = float(plan["stop"])
        elif trail_or:
            plan = pos["plan"]
            params = self._stock_params_now()
            extreme = float(bar["h"]) if pos["side"] == "long" else float(bar["l"])
            market.ratchet_stock_stop(
                plan, extreme,
                arm_r=float(params.get("or_break_trail_arm_r", config.OR_BREAK_TRAIL_ARM_R)),
                trail_r=float(params.get("or_break_trail_offset_r", config.OR_BREAK_TRAIL_OFFSET_R)),
            )
            pos["stop"] = float(plan["stop"])
        pos["last"] = float(bar["c"])

    def _open_from_pending(self, symbol, item, bar, stamp):
        asset = item["asset_class"]
        if not self._fresh(item["signal_time"], stamp, asset):
            return None
        if asset == "stock" and (self.stock_halted or not self._in_entry_window(stamp)):
            return None
        if asset == "crypto" and (self.crypto_halted or self._cooled(symbol, stamp)):
            return None
        if not self._cap_ok(asset, extra=0):
            return None
        sig = item["signal"]
        side = "short" if sig.get("side") == "short" else "long"
        entry = fill_price(bar["o"], side, asset, self.costs, opening=True)
        stop = float(sig["stop"])
        target = float(sig["target"])
        if side == "long" and not stop < entry:
            return None
        if side == "short" and not stop > entry:
            return None
        qty = item["qty"]
        if asset == "stock" and int(qty) < 1:
            return None
        if asset == "crypto" and qty <= 0:
            return None
        fee = fee_dollars(entry, qty, asset, self.costs)
        if asset == "crypto" and self.cash + 1e-9 < entry * qty + fee:
            return None
        pos = {
            "symbol": symbol, "asset_class": asset, "setup": sig.get("setup") or "unknown",
            "quality": sig.get("quality"), "side": side, "qty": qty, "entry": entry,
            "stop": stop, "initial_stop": stop, "target": target, "opened": stamp,
            "entry_fee": fee, "last": float(bar["c"]),
        }
        if asset == "crypto":
            pos["plan"] = {
                "entry": entry, "stop": stop, "initial_stop": stop,
                "initial_risk": abs(entry - stop), "peak": max(entry, float(bar["h"])),
            }
            self.cash -= entry * qty + fee
        elif (asset == "stock" and pos["setup"] == "or_break"
              and bool(self._stock_params_now().get("or_break_trail"))):
            pos["trail_or_break"] = True
            plan = {
                "side": side, "entry": entry, "stop": stop, "initial_stop": stop,
                "initial_risk": abs(entry - stop),
            }
            if side == "long":
                plan["peak"] = max(entry, float(bar["h"]))
            else:
                plan["trough"] = min(entry, float(bar["l"]))
            pos["plan"] = plan
        self.realized -= fee
        if asset == "stock":
            self.stock_trades += 1
            self.stock_realized_today -= fee
        else:
            self.crypto_trades += 1
            self.crypto_realized_today -= fee
        self.open[symbol] = pos
        return pos

    def _close(self, pos, raw_price, reason, stamp, ambiguous=False):
        symbol = pos["symbol"]
        self.open.pop(symbol, None)
        side = pos["side"]
        asset = pos["asset_class"]
        exit_fill = fill_price(raw_price, side, asset, self.costs, opening=False)
        qty = pos["qty"]
        if side == "short":
            gross = (pos["entry"] - exit_fill) * qty
        else:
            gross = (exit_fill - pos["entry"]) * qty
        exit_fee = fee_dollars(exit_fill, qty, asset, self.costs)
        entry_fee = float(pos.get("entry_fee") or 0)
        net = gross - entry_fee - exit_fee
        self.realized += gross - exit_fee
        if asset == "stock":
            self.stock_realized_today += gross - exit_fee
            self.cash += net
        else:
            self.crypto_realized_today += gross - exit_fee
            self.cash += exit_fill * qty - exit_fee
            try:
                minutes = int(config.CRYPTO_COOLDOWN_MINUTES or 0)
            except (TypeError, ValueError):
                minutes = 0
            if minutes > 0:
                self.cooldowns[symbol] = stamp + timedelta(minutes=minutes)
        risk = abs(pos["entry"] - pos["initial_stop"]) * qty
        self.trades.append({
            "setup": pos["setup"], "asset_class": asset, "symbol": symbol, "side": side,
            "qty": qty, "entry": pos["entry"], "exit": exit_fill,
            "entry_time": pos["opened"], "exit_time": stamp,
            "gross_pnl": gross, "fees": entry_fee + exit_fee, "pnl": net,
            "r_multiple": (net / risk) if risk > 1e-12 else None,
            "exit_reason": reason, "quality": pos.get("quality"),
            "ambiguous": bool(ambiguous),
        })

    def _fresh(self, signal_time, bar_time, asset):
        delta = (bar_time - signal_time).total_seconds()
        if delta <= 0:
            return False
        if asset == "stock":
            if signal_time.astimezone(ET).date() != bar_time.astimezone(ET).date():
                return False
            return delta <= 5 * 60
        return delta <= 30 * 60

    def _cooled(self, symbol, stamp):
        until = self.cooldowns.get(symbol)
        return until is not None and stamp < until

    def _flatten_clock(self):
        minutes = int(config.FLATTEN_MINUTES_BEFORE_CLOSE or 0)
        close = datetime(2000, 1, 1, 16, 0) - timedelta(minutes=max(minutes, 0))
        return close.time()

    def _in_entry_window(self, stamp):
        clock = stamp.astimezone(ET).time()
        return RTH_OPEN <= clock < self._flatten_clock()

    def _equity(self):
        return self.start_equity + self.realized + self._unrealized()

    def _unrealized(self, asset=None):
        total = 0.0
        for pos in self.open.values():
            if asset and pos["asset_class"] != asset:
                continue
            last = float(pos.get("last", pos["entry"]))
            if pos["side"] == "short":
                total += (pos["entry"] - last) * pos["qty"]
            else:
                total += (last - pos["entry"]) * pos["qty"]
        return total

    def _stock_day_pnl(self):
        return self.stock_realized_today + self._unrealized("stock")

    def _crypto_day_pnl(self):
        pnl = self.crypto_realized_today
        for symbol, pos in self.open.items():
            if pos["asset_class"] != "crypto":
                continue
            last = float(pos.get("last", pos["entry"]))
            mark = (last - pos["entry"]) * pos["qty"]
            pnl += mark - float(self.crypto_basis.get(symbol, 0) or 0)
        return pnl

    def _stock_account(self):
        equity = self._equity()
        return {
            "equity": equity, "buying_power": equity * 2,
            "daytrading_buying_power": equity * 4, "multiplier": 4,
            "day_pnl": self._stock_day_pnl(), "shorting_enabled": True,
        }

    def _crypto_account(self):
        equity = self._equity()
        cash = max(self.cash, 0.0)
        return {
            "equity": equity, "cash": cash,
            "non_marginable_buying_power": cash, "buying_power": max(cash, 0.0),
        }

    def _crypto_rules(self):
        return {
            "tradable": True, "min_notional": config.CRYPTO_MIN_NOTIONAL,
            "min_order_size": None, "min_trade_increment": None,
        }

    def _counts(self, asset):
        opens = sum(1 for pos in self.open.values() if pos["asset_class"] == asset)
        pending = sum(1 for item in self.pending.values() if item["asset_class"] == asset)
        return opens, pending

    def _cap_ok(self, asset, extra):
        opens, pending = self._counts(asset)
        if asset == "stock":
            # A zero stock cap blocks new opens, matching RiskManager.
            cap = int(config.MAX_TRADES_PER_DAY or 0)
            trades = self.stock_trades
            max_pos = int(config.MAX_OPEN_POSITIONS)
            if trades + pending + extra > cap:
                return False
        else:
            # Zero on the crypto cap means unlimited, matching daily_trade_cap().
            cap = int(config.CRYPTO_MAX_TRADES_PER_DAY or 0)
            trades = self.crypto_trades
            max_pos = int(config.CRYPTO_MAX_OPEN_POSITIONS)
            if cap and trades + pending + extra > cap:
                return False
        if opens + pending + extra > max_pos:
            return False
        return True

    def _fit_gross(self, asset, price, qty, whole):
        equity = self._equity()
        if equity <= 0 or price <= 0 or qty <= 0:
            return 0
        pct = config.MAX_GROSS_EXPOSURE_PCT if asset == "stock" else config.CRYPTO_MAX_GROSS_EXPOSURE_PCT
        cap = equity * float(pct) / 100.0
        used = 0.0
        for pos in self.open.values():
            if pos["asset_class"] == asset:
                used += abs(pos["qty"] * float(pos.get("last", pos["entry"])))
        for item in self.pending.values():
            if item["asset_class"] == asset:
                used += abs(float(item["qty"]) * float(item["signal"]["entry"]))
        room = cap - used
        if room <= 0:
            return 0
        if whole:
            return max(min(int(qty), int(room // price)), 0)
        fitted = min(float(qty), room / price)
        fitted = quantize_qty(fitted)
        minimum = float(config.CRYPTO_MIN_NOTIONAL or 0)
        if minimum and fitted * price + 1e-9 < minimum:
            return 0.0
        return fitted

    def _queue(self, sig, asset, stamp):
        symbol = sig["symbol"]
        if symbol in self.open or symbol in self.pending:
            return False
        if asset == "crypto" and (self.crypto_halted or self._cooled(symbol, stamp)):
            return False
        if asset == "stock" and self.stock_halted:
            return False
        if not self._cap_ok(asset, extra=1):
            return False
        price = float(sig["entry"])
        stop = float(sig["stop"])
        factor = float(sig.get("size_factor") or 1)
        if asset == "stock":
            qty = shares_for(price, stop, self._stock_account(), factor)
            qty = self._fit_gross(asset, price, qty, whole=True)
            if qty < 1:
                return False
        else:
            reserved = 0.0
            for item in self.pending.values():
                if item["asset_class"] == "crypto":
                    reserved += abs(float(item["qty"]) * float(item["signal"]["entry"]))
            qty = crypto_qty_for(
                price, stop, self._crypto_account(), factor, self._crypto_rules(),
                day_pnl=self._crypto_day_pnl(), reserved_usd=reserved)
            qty = self._fit_gross(asset, price, qty, whole=False)
            if qty <= 0:
                return False
        self.pending[symbol] = {
            "signal": sig, "asset_class": asset, "signal_time": stamp,
            "qty": qty, "score": float(sig.get("score") or 0),
        }
        return True

    def _queue_entries(self, stamp, by_symbol):
        stock, crypto = [], []
        stock_params = self._stock_params_now()
        stock_rows = []
        stock_candidates = []
        for symbol, (idx, _bar) in by_symbol.items():
            history = self.series[symbol][:idx + 1]
            asset = self.klass[symbol]
            if asset == "stock":
                if self.stock_halted or not self._in_entry_window(stamp):
                    continue
                summary = market.summarize(
                    history, None, now=stamp,
                    opening_range_minutes=stock_params.get("opening_range_minutes") or 5)
                summary["symbol"] = symbol
                stock_rows.append(summary)
                if symbol not in self.open and symbol not in self.pending:
                    stock_candidates.append((symbol, history, summary))
            else:
                if symbol in self.open or symbol in self.pending:
                    continue
                if self.crypto_halted or self._cooled(symbol, stamp):
                    continue
                params = self._crypto_params_now()
                summary = crypto_market.summarize(history, None, now=stamp)
                crypto.extend(crypto_market.signals_for(
                    symbol, history, summary, params, now=stamp))
        bench = market.benchmark_change(stock_rows)
        for symbol, history, summary in stock_candidates:
            stock.extend(market.signals_for(
                symbol, history, summary, stock_params, now=stamp,
                benchmark_change_pct=bench))
        self._take(stock, "stock", 1, stamp)
        try:
            per_cycle = max(int(config.CRYPTO_ENTRIES_PER_CYCLE or 1), 1)
        except (TypeError, ValueError):
            per_cycle = 1
        self._take(crypto, "crypto", per_cycle, stamp)

    def _take(self, signals, asset, limit, stamp):
        taken = 0
        for sig in sorted(signals, key=lambda s: s.get("score") or 0, reverse=True):
            if taken >= limit:
                return
            if sig.get("symbol") not in self.klass:
                continue
            if asset == "crypto" and sig.get("side") not in (None, "long"):
                continue
            if self._queue(sig, asset, stamp):
                taken += 1

    def _flatten_asset(self, asset, stamp, reason, by_symbol=None):
        for symbol in list(self.open):
            pos = self.open.get(symbol)
            if pos is None or pos["asset_class"] != asset:
                continue
            raw = float(pos.get("last", pos["entry"]))
            if by_symbol and symbol in by_symbol:
                raw = float(by_symbol[symbol][1]["c"])
            self._close(pos, raw, reason, stamp)
        self._drop_pending(asset)

    def _drop_pending(self, asset):
        for symbol in list(self.pending):
            if self.pending[symbol]["asset_class"] == asset:
                self.pending.pop(symbol, None)

    def _enforce_halts(self, stamp, by_symbol):
        start = self.day_start_equity or self.start_equity
        if start <= 0:
            return
        stock_pct = self._stock_day_pnl() / start * 100
        crypto_pct = self._crypto_day_pnl() / start * 100
        if not self.stock_halted and stock_pct <= -float(config.DAILY_LOSS_LIMIT_PCT):
            self.stock_halted = True
            self.halts.append({"day": self.day.isoformat(), "asset_class": "stock"})
            self._flatten_asset("stock", stamp, "halt", by_symbol)
        if not self.crypto_halted and crypto_pct <= -float(config.CRYPTO_DAILY_LOSS_LIMIT_PCT):
            self.crypto_halted = True
            self.halts.append({"day": self.day.isoformat(), "asset_class": "crypto"})
            self._flatten_asset("crypto", stamp, "halt", by_symbol)

    def _enforce_eod(self, stamp, by_symbol):
        if stamp.astimezone(ET).time() < self._flatten_clock():
            return
        if any(pos["asset_class"] == "stock" for pos in self.open.values()) or any(
                item["asset_class"] == "stock" for item in self.pending.values()):
            self._flatten_asset("stock", stamp, "eod", by_symbol)


def run_backtest(**kwargs):
    return Backtester(**kwargs).run()


def _load_bars_file(path):
    with open(path) as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("bars file must be a JSON object of symbol -> bars")
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="backtest.py",
        description="Replay Alpaca or injected bars through the live stock and crypto setups.")
    parser.add_argument("--mode", choices=("stocks", "crypto", "both"), default="both")
    parser.add_argument("--days", type=int, default=30, help="Lookback when fetching Alpaca bars.")
    parser.add_argument("--symbols", default="", help="Comma-separated symbols. Default is the live watchlist.")
    parser.add_argument("--equity", type=float, default=100_000)
    parser.add_argument("--stock-slippage-pct", type=float, default=0.0,
                        help="Per-side stock slippage in percent. Commission stays $0 unless overridden.")
    parser.add_argument("--stock-commission", type=float, default=0.0,
                        help="Stock commission in dollars per share per fill.")
    parser.add_argument("--crypto-fee-pct", type=float, default=None,
                        help="Taker fee percent per side. Default is CRYPTO_TAKER_FEE_PCT (0.25).")
    parser.add_argument("--crypto-spread-pct", type=float, default=None,
                        help="Round-trip spread percent. Default is CRYPTO_SPREAD_BUFFER_PCT (0.10).")
    parser.add_argument("--bars", default="", help="JSON file of symbol -> bars. Skips Alpaca entirely.")
    parser.add_argument("--json", dest="json_path", default="", help="Write the report JSON here.")
    parser.add_argument("--csv", dest="csv_path", default="", help="Write closed trades as CSV here.")
    oos_group = parser.add_mutually_exclusive_group()
    oos_group.add_argument("--exclude-oos", action="store_true",
                           help="Drop the frozen OOS dates before running (use for tuning/grids).")
    oos_group.add_argument("--oos-only", action="store_true",
                           help="Run only on the frozen OOS dates (final evaluation).")
    parser.add_argument("--oos-start", default=None,
                        help="First frozen OOS date, YYYY-MM-DD ET, inclusive. Default FROZEN_OOS_START.")
    parser.add_argument("--oos-end", default=None,
                        help="Last frozen OOS date, YYYY-MM-DD ET, inclusive. Default FROZEN_OOS_END.")
    args = parser.parse_args(argv)
    symbols = [part.strip() for part in args.symbols.split(",") if part.strip()] or None
    try:
        bars = _load_bars_file(args.bars) if args.bars else None
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Could not read bars file: {exc}", file=sys.stderr)
        return 2
    costs = resolve_costs({
        "stock_commission_per_share": args.stock_commission,
        "stock_slippage_pct": args.stock_slippage_pct,
        "crypto_fee_pct": args.crypto_fee_pct,
        "crypto_spread_pct": args.crypto_spread_pct,
    })
    oos = None
    if args.exclude_oos or args.oos_only:
        try:
            if bars is None:
                bars = fetch_history(args.mode, symbols or (
                    [s.upper() for s in config.WATCHLIST] if args.mode == "stocks"
                    else list(config.CRYPTO_WATCHLIST) if args.mode == "crypto"
                    else [s.upper() for s in config.WATCHLIST] + list(config.CRYPTO_WATCHLIST)),
                    args.days)
            tuning, held = split_frozen_oos(bars, args.oos_start, args.oos_end)
        except Exception as exc:
            print(f"Could not apply the frozen OOS slice: {exc}", file=sys.stderr)
            return 2
        bars = tuning if args.exclude_oos else held
        oos = {
            "selection": "excluding frozen OOS" if args.exclude_oos else "frozen OOS only",
            "start": args.oos_start or FROZEN_OOS_START,
            "end": args.oos_end or FROZEN_OOS_END,
        }
    try:
        report = run_backtest(
            bars=bars, mode=args.mode, symbols=symbols, days=args.days,
            equity=args.equity, costs=costs, oos=oos)
    except Exception as exc:
        print(f"Backtest failed: {exc}", file=sys.stderr)
        return 1
    print(render_table(report))
    if args.json_path:
        _write_json(args.json_path, report)
    if args.csv_path:
        _write_csv(args.csv_path, report.get("trades") or [])
    return 0


if __name__ == "__main__":
    sys.exit(main())
