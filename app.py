"""One process that does everything: runs the trading agent in the background and
serves the password-protected dashboard. This is what the cloud server runs.

    python app.py     -> dashboard on http://localhost:8000 (or $PORT on a server)
"""
import json
import os
import threading
from datetime import datetime
from functools import wraps

from flask import Flask, Response, jsonify, request, send_from_directory

import config
import stats
from agent import Trader, log
from broker import Broker

app = Flask(__name__, static_folder="static")
broker = Broker()
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
agent_status = {"running": False, "started": None, "crashed": None}


def protected(fn):
    """Simple password gate so strangers can't see your account or hit CLOSE ALL."""
    @wraps(fn)
    def wrapper(*a, **kw):
        auth = request.authorization
        if PASSWORD and not (auth and auth.password == PASSWORD):
            return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="Daytrader"'})
        return fn(*a, **kw)
    return wrapper


def read_log(n=400):
    if not os.path.exists(config.LOG_FILE):
        return []
    with open(config.LOG_FILE) as f:
        return [json.loads(l) for l in f.readlines()[-n:] if l.strip()]


@app.route("/")
@protected
def index():
    return send_from_directory("static", "index.html")


@app.route("/api/state")
@protected
def state():
    out = {"mode": "LIVE" if config.LIVE else "PAPER", "agent": agent_status,
           "watchlist": config.WATCHLIST, "aggression": config.AGGRESSION, "limits": {
        "max_position_pct": config.MAX_POSITION_PCT, "max_positions": config.MAX_OPEN_POSITIONS,
        "gross_pct": config.MAX_GROSS_EXPOSURE_PCT,
        "max_trades": config.MAX_TRADES_PER_DAY, "daily_loss_pct": config.DAILY_LOSS_LIMIT_PCT}}
    try:
        clock = broker.clock()
        out["clock"] = {k: v for k, v in clock.items() if not k.startswith("_")}
        out["account"] = broker.account()
        out["positions"] = broker.positions()
        out["stats"] = stats.build(broker.filled_orders(days=30))
        out["equity_today"] = broker.portfolio_history("1D", "5Min")
        out["equity_month"] = broker.portfolio_history("1M", "1D")
    except Exception as e:
        out["error"] = str(e)
    out["events"] = [e for e in read_log() if e["type"] in
                     ("thought", "trade", "blocked", "summary", "halted", "flatten",
                      "error", "start", "declined", "fallback")][-60:]
    return jsonify(out)


@app.route("/api/flatten", methods=["POST"])
@protected
def flatten():
    broker.close_all()
    log("flatten", why="manual kill switch")
    return jsonify({"ok": True})


def run_agent():
    agent_status.update(running=True, started=datetime.now().isoformat(timespec="seconds"))
    try:
        Trader(broker=broker).run()
    except Exception as e:
        agent_status.update(running=False, crashed=str(e))
        log("error", error=f"Agent stopped: {e}")


if __name__ == "__main__":
    if not (config.ALPACA_KEY and config.ALPACA_SECRET and config.ANTHROPIC_KEY):
        raise SystemExit("Missing keys. Set ALPACA_API_KEY, ALPACA_SECRET_KEY, ANTHROPIC_API_KEY.")
    if not PASSWORD:
        print("WARNING: DASHBOARD_PASSWORD is not set, so anyone with the link can see it.")
    threading.Thread(target=run_agent, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", config.DASHBOARD_PORT)))
