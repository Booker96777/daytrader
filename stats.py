"""Turns raw filled orders into round-trip trades and performance stats."""
from collections import defaultdict, deque
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def round_trips(fills):
    """Match each sell against earlier buys of the same symbol (first in, first out)."""
    open_lots = defaultdict(deque)  # symbol -> deque of [qty, price, time]
    trades = []
    for f in sorted(fills, key=lambda f: f["time"]):
        lots = open_lots[f["symbol"]]
        if f["side"] == "buy":
            lots.append([f["qty"], f["price"], f["time"]])
            continue
        qty = f["qty"]
        while qty > 0 and lots:
            lot = lots[0]
            used = min(qty, lot[0])
            pnl = (f["price"] - lot[1]) * used
            trades.append({"symbol": f["symbol"], "qty": used, "entry": lot[1], "exit": f["price"],
                           "opened": lot[2], "closed": f["time"], "pnl": pnl,
                           "pnl_pct": (f["price"] / lot[1] - 1) * 100,
                           "minutes": (f["time"] - lot[2]).total_seconds() / 60})
            lot[0] -= used
            qty -= used
            if lot[0] <= 0:
                lots.popleft()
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
