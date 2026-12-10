"""Turns raw filled orders into round-trip trades and performance stats."""
from collections import defaultdict, deque
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def round_trips(fills):
    """Match fills into round trips, long or short, first in first out.

    A buy with no short lot opens a long. A sell with no long lot opens a short.
    Covering a short profits when the buy is cheaper than the sale.
    """
    open_lots = defaultdict(deque)  # symbol -> deque of [signed qty, price, time]
    trades = []
    for f in sorted(fills, key=lambda f: f["time"]):
        lots = open_lots[f["symbol"]]
        signed = f["qty"] if f["side"] == "buy" else -f["qty"]
        while abs(signed) > 1e-9 and lots and (lots[0][0] > 0) != (signed > 0):
            lot = lots[0]
            used = min(abs(signed), abs(lot[0]))
            long_lot = lot[0] > 0
            entry, exit_px = lot[1], f["price"]
            if long_lot:
                pnl = (exit_px - entry) * used
                pnl_pct = (exit_px / entry - 1) * 100
                side = "long"
                lot[0] -= used
            else:
                pnl = (entry - exit_px) * used
                pnl_pct = (entry - exit_px) / entry * 100 if entry else 0
                side = "short"
                lot[0] += used
            trades.append({"symbol": f["symbol"], "side": side, "qty": used,
                           "entry": entry, "exit": exit_px,
                           "opened": lot[2], "closed": f["time"], "pnl": pnl,
                           "pnl_pct": pnl_pct,
                           "minutes": (f["time"] - lot[2]).total_seconds() / 60})
            signed = signed + used if signed < 0 else signed - used
            if abs(lot[0]) <= 1e-9:
                lots.popleft()
        if abs(signed) > 1e-9:
            lots.append([signed, f["price"], f["time"]])
    return trades


def summarize(trades):
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] <= 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    return {
        "count": len(trades),
        "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / len(trades) * 100 if trades else 0,
        "realized_pnl": gross_win - gross_loss,
        "avg_win": gross_win / len(wins) if wins else 0,
        "avg_loss": -gross_loss / len(losses) if losses else 0,
        "profit_factor": gross_win / gross_loss if gross_loss else None,
        "best": max((t["pnl"] for t in trades), default=0),
        "worst": min((t["pnl"] for t in trades), default=0),
        "avg_hold_min": sum(t["minutes"] for t in trades) / len(trades) if trades else 0,
    }


def build(fills):
    from datetime import datetime
    trades = round_trips(fills)
    today = datetime.now(ET).date()
    todays = [t for t in trades if t["closed"].astimezone(ET).date() == today]
    fmt = lambda d: d.astimezone(ET).strftime("%b %d %H:%M")
    recent = [{**t, "opened": fmt(t["opened"]), "closed": fmt(t["closed"])} for t in reversed(trades[-50:])]
    return {"today": summarize(todays), "all_time": summarize(trades), "trades": recent,
            "fills_today": sum(1 for f in fills if f["time"].astimezone(ET).date() == today)}
