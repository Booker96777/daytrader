"""One process that does everything: the equity agent, the 24/7 crypto engine,
and the password-protected dashboard.

    python app.py     -> dashboard on http://localhost:8000 (or $PORT on a server)

The two trading loops are daemon threads. Neither one calls into the other, so
a long equity model turn cannot stall crypto, and the crypto cycle cannot stall
the dashboard.
"""
import hmac
import json
import os
import threading
from datetime import datetime
from functools import wraps

from flask import Flask, Response, jsonify, request, send_from_directory

import config
import learning
import llm
import setup_pnl
import stats
import virtual_books
from agent import Trader, log
from broker import Broker
from config import is_crypto_position, normalize_crypto_symbol
from crypto_agent import CryptoTrader
import pipeline  # dashboard pipeline view (display only)
import research  # structured research-bias / event-avoidance hook (shrink-only)
import event_blackout  # macro / earnings blackout for new stock entries

app = Flask(__name__, static_folder="static")
broker = Broker()
PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
agent_status = {"running": False, "started": None, "crashed": None}
crypto_status = {"running": False, "started": None, "crashed": None,
                 "enabled": config.CRYPTO_ENABLED, "trader": None}

FEED_TYPES = (
    "thought", "trade", "blocked", "summary", "halted", "flatten",
    "error", "start", "declined", "fallback",
    "crypto_trade", "crypto_blocked", "crypto_stop", "crypto_target",
    "crypto_trail", "crypto_halt", "crypto_flatten", "crypto_fallback",
    "crypto_error", "crypto_declined", "crypto_start", "crypto_paused",
    "crypto_resume", "crypto_disabled",
    "setup_pnl", "setup_pnl_summary",
    "learning_review", "learning_lessons", "learning_error",
    "research_action",
    "event_blackout",
)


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


def _notional(positions):
    return sum(abs(float(p.get("market_value") or 0)) for p in positions)


def _unrealized(positions):
    return sum(float(p.get("unrealized_pnl") or 0) for p in positions)


def crypto_payload(positions, trader):
    """Dashboard block for the crypto book. Safe when the engine has not started."""
    plans = {}
    if trader is not None:
        view = trader.status()
        plans = trader.risk.plans or {}
    elif not config.CRYPTO_ENABLED:
        view = {"enabled": False, "running": False, "status": "disabled", "session": "24/7",
                "cycle_minutes": config.CRYPTO_CYCLE_MINUTES, "watchlist": list(config.CRYPTO_WATCHLIST),
                "trades_today": 0, "halted_reason": None, "paused": False, "day": None,
                "day_pnl": 0.0, "day_pnl_pct": 0.0, "last": None, "plans": {},
                "limits": _crypto_limits()}
    else:
        view = {"enabled": True, "running": bool(crypto_status.get("running")),
                "status": "starting" if crypto_status.get("running") else "off",
                "session": "24/7", "cycle_minutes": config.CRYPTO_CYCLE_MINUTES,
                "watchlist": list(config.CRYPTO_WATCHLIST), "trades_today": 0,
                "halted_reason": crypto_status.get("crashed"), "paused": False, "day": None,
                "day_pnl": 0.0, "day_pnl_pct": 0.0, "last": None, "plans": {},
                "limits": _crypto_limits()}
    crypto_positions = []
    equity_positions = []
    for pos in positions or []:
        if is_crypto_position(pos):
            sym = normalize_crypto_symbol(pos.get("symbol"))
            plan = plans.get(sym) or {}
            crypto_positions.append({
                **pos,
                "symbol": sym or pos.get("symbol"),
                "stop": plan.get("stop"),
                "target": plan.get("target"),
                "peak": plan.get("peak"),
                "initial_stop": plan.get("initial_stop"),
                "setup": plan.get("setup"),
            })
        else:
            equity_positions.append(pos)
    equity_exposure = _notional(equity_positions)
    crypto_exposure = _notional(crypto_positions)
    view["positions"] = crypto_positions
    view["exposure"] = crypto_exposure
    view["equity_positions"] = len(equity_positions)
    view["open_positions"] = len(crypto_positions)
    return view, {
        "equity": equity_exposure,
        "crypto": crypto_exposure,
        "combined": equity_exposure + crypto_exposure,
        "equity_unrealized": _unrealized(equity_positions),
        "crypto_unrealized": _unrealized(crypto_positions),
        "crypto_day_pnl": view.get("day_pnl") or 0.0,
        "crypto_day_pnl_pct": view.get("day_pnl_pct") or 0.0,
    }


def _crypto_limits():
    return config.crypto_limits()


def _record_crypto_closes(trader, positions):
    if trader is None:
        return
    for pos in positions:
        if not is_crypto_position(pos):
            continue
        sym = normalize_crypto_symbol(pos.get("symbol"))
        plan = dict((trader.risk.plans or {}).get(sym) or {})
        entry = float(pos.get("avg_entry") or 0)
        price = float(pos.get("price") or entry)
        qty = abs(float(pos.get("qty") or 0))
        trader.risk.record_close(pos.get("symbol"), (price - entry) * qty)
        try:
            setup_pnl.note_close(
                symbol=sym, asset_class="crypto", qty=qty, exit_price=price,
                reason="manual", entry=entry, stop=plan.get("initial_stop") or plan.get("stop"),
                setup=plan.get("setup"), side="long")
        except Exception:
            pass
    trader.risk.clear_plans()
    trader.risk.save()


def books_payload(account, positions, crypto_view=None, clock=None):
    """Stocks and Crypto virtual paper balances plus the Alpaca reconciliation.

    None when the books are off (VIRTUAL_BOOKS_ENABLED=0) or Alpaca did not
    answer, so the dashboard falls back to the whole-account view.
    """
    books = virtual_books.books_for(broker)
    if books is None or not account:
        return None
    try:
        views = books.refresh(broker, account=account, positions=positions)
    except Exception as e:
        return {"error": str(e)}
    if not views:
        return None
    crypto_view = crypto_view or {}
    # Crypto rows carry the engine's stop / target / setup.
    if crypto_view.get("positions") is not None:
        views["crypto"]["positions"] = crypto_view["positions"]
    views["crypto"]["status"] = crypto_view.get("status") or (
        "running" if crypto_status.get("running") else "off")
    views["crypto"]["halted_reason"] = crypto_view.get("halted_reason")
    views["crypto"]["trades_today"] = crypto_view.get("trades_today")
    if agent_status.get("crashed"):
        stock_status = "crashed"
    elif not agent_status.get("running"):
        stock_status = "off"
    elif clock and not clock.get("is_open"):
        stock_status = "market closed"
    else:
        stock_status = "running"
    views["stocks"]["status"] = stock_status
    views["stocks"]["halted_reason"] = agent_status.get("crashed")
    for name in virtual_books.BOOKS:
        try:
            views[name]["chart"] = books.chart(name)
        except Exception as e:  # the curve is a bonus; never fail the books payload
            views[name]["chart"] = {"points": [], "markers": [], "baseline": None, "error": str(e)}
    return views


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
    positions = []
    try:
        clock = broker.clock()
        out["clock"] = {k: v for k, v in clock.items() if not k.startswith("_")}
        out["account"] = broker.account()
        positions = broker.positions()
        out["positions"] = positions
        fills = broker.filled_orders(days=30)
        # The dashboard is stocks-only: leave crypto fills out of the stats and trade list.
        out["stats"] = stats.build([f for f in fills if not is_crypto_position(f)])
        out["equity_today"] = broker.portfolio_history("1D", "5Min")
        out["equity_month"] = broker.portfolio_history("1M", "1D")
    except Exception as e:
        out["error"] = str(e)
        out["positions"] = positions
    crypto, exposure = crypto_payload(positions, crypto_status.get("trader"))
    equity = float((out.get("account") or {}).get("equity") or 0)
    if equity:
        exposure["equity_pct"] = exposure["equity"] / equity * 100
        exposure["crypto_pct"] = exposure["crypto"] / equity * 100
        exposure["combined_pct"] = exposure["combined"] / equity * 100
    out["crypto"] = crypto
    out["exposure"] = exposure
    out["books"] = books_payload(out.get("account"), positions, crypto, out.get("clock"))
    crypto_status_public = {k: v for k, v in crypto_status.items() if k != "trader"}
    out["crypto_engine"] = crypto_status_public
    out["setup_pnl"] = setup_pnl.public_summary()
    out["learning"] = learning.public_state()
    try:
        out["research"] = research.status()
    except Exception as e:
        out["research"] = {"active": False, "error": str(e)}
    try:
        out["event_blackout"] = event_blackout.status()
    except Exception as e:
        out["event_blackout"] = {"enabled": None, "error": str(e)}
    out["events"] = [e for e in read_log() if e.get("type") in FEED_TYPES][-60:]
    # Display only: last event per pipeline stage and the latest decision, for the
    # dashboard's pipeline strip. It reads the log tail, so the periodic
    # setup_pnl_summary lines cannot push real events out of view.
    try:
        out["pipeline"] = pipeline.build(pipeline.tail_rows(config.LOG_FILE))
    except Exception as e:
        out["pipeline"] = {"stages": [], "signal": None, "error": str(e)}
    return jsonify(out)


@app.route("/api/flatten", methods=["POST"])
@protected
def flatten():
    trader = crypto_status.get("trader")
    if trader:
        trader.pause(why="manual kill switch")
    try:
        before = broker.positions()
    except Exception:
        before = []
    broker.close_all()
    _record_crypto_closes(trader, before)
    try:
        setup_pnl.track_flatten(before, "manual")
    except Exception:
        pass
    log("flatten", why="manual kill switch")
    return jsonify({"ok": True})


@app.route("/api/flatten/crypto", methods=["POST"])
@protected
def flatten_crypto():
    """Close crypto only and pause new crypto entries until RESUME."""
    trader = crypto_status.get("trader")
    if trader:
        trader.pause(why="manual crypto flatten")
        trader.flatten(why="manual crypto flatten")
    else:
        for pos in broker.positions():
            if is_crypto_position(pos):
                broker.close_crypto_position(pos.get("symbol"))
        log("crypto_flatten", why="manual crypto flatten")
    return jsonify({"ok": True})


@app.route("/api/crypto/resume", methods=["POST"])
@protected
def resume_crypto():
    trader = crypto_status.get("trader")
    if trader is None:
        return jsonify({"ok": False, "error": "crypto engine is not running"}), 409
    trader.resume()
    return jsonify({"ok": True})


def _research_auth():
    """Bearer check for research writes. Fails closed: 503 when no token is
    configured, 401 when the token is missing or wrong."""
    token = (os.getenv("RESEARCH_API_TOKEN") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "RESEARCH_API_TOKEN is not configured"}), 503
    header = request.headers.get("Authorization", "")
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.strip().encode("utf-8"), token.encode("utf-8")):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    return None


@app.route("/api/research", methods=["GET"])
@protected
def research_get():
    brief, error = research.load_brief()
    view = research.status()
    return jsonify({"ok": True, "brief": brief, **view})


@app.route("/api/research", methods=["POST"])
def research_post():
    denied = _research_auth()
    if denied:
        return denied
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"ok": False, "error": "body must be JSON"}), 400
    try:
        brief = research.normalize_brief(payload)
    except research.ResearchError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    try:
        research.save_brief(brief)
    except OSError as e:
        return jsonify({"ok": False, "error": f"could not persist brief: {e}"}), 500
    research.record_action("brief_saved", "all", "", "", f"research brief saved: {brief.get('summary', '')}", brief=brief)
    return jsonify({"ok": True, "brief": brief, "active": research.active_brief() is not None})


@app.route("/api/research", methods=["DELETE"])
def research_delete():
    denied = _research_auth()
    if denied:
        return denied
    removed = research.clear_brief()
    research.record_action("brief_cleared", "all", "", "", "research brief cleared")
    return jsonify({"ok": True, "cleared": removed})


def run_agent():
    agent_status.update(running=True, started=datetime.now().isoformat(timespec="seconds"))
    try:
        Trader(broker=broker).run()
    except Exception as e:
        agent_status.update(running=False, crashed=str(e))
        log("error", error=f"Agent stopped: {e}")


def run_crypto():
    if not config.CRYPTO_ENABLED:
        crypto_status.update(running=False, enabled=False, trader=None)
        log("crypto_disabled", why="CRYPTO_ENABLED is off")
        return
    crypto_status.update(running=True, enabled=True,
                         started=datetime.now().isoformat(timespec="seconds"))
    try:
        # Own Alpaca clients so a slow equity request cannot block a crypto order.
        trader = CryptoTrader(broker=Broker())
        crypto_status["trader"] = trader
        trader.run()
    except Exception as e:
        crypto_status.update(running=False, crashed=str(e))
        log("crypto_error", error=f"Crypto engine stopped: {e}")


def run_learning():
    """Stats refresh, lesson distillation, and the nightly review. Never trades."""
    try:
        learning.run_loop(client_factory=llm.make_client if llm.api_key_for() else None)
    except Exception as e:
        log("learning_error", error=f"Learning loop stopped: {e}")


def start_background():
    """Start the equity loop and, unless disabled, the crypto loop. Returns the threads."""
    threads = [threading.Thread(target=run_agent, name="equities", daemon=True)]
    if config.CRYPTO_ENABLED:
        threads.append(threading.Thread(target=run_crypto, name="crypto", daemon=True))
    if learning.ENABLED:
        threads.append(threading.Thread(target=run_learning, name="learning", daemon=True))
    for thread in threads:
        thread.start()
    return threads


if __name__ == "__main__":
    if not (config.ALPACA_KEY and config.ALPACA_SECRET and llm.api_key_for()):
        raise SystemExit(f"Missing keys. Set ALPACA_API_KEY, ALPACA_SECRET_KEY, {llm.key_env_name()}.")
    if not PASSWORD:
        print("WARNING: DASHBOARD_PASSWORD is not set, so anyone with the link can see it.")
    start_background()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", config.DASHBOARD_PORT)))
