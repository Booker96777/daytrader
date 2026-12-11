"""All settings live here. Values come from the environment, with aggression profiles underneath.

AGGRESSION=high is the default: wider size, a 1-minute cycle, loose setups.
AGGRESSION=low restores the old conservative book. Any explicit MAX_* / CYCLE_MINUTES /
WATCHLIST / OPENING_RANGE_MINUTES value overrides the profile.
"""
import os
from datetime import datetime, time

from dotenv import load_dotenv

load_dotenv()

# Old 8-name book, used when AGGRESSION=low and WATCHLIST is unset.
CONSERVATIVE_WATCHLIST = "SPY,QQQ,IWM,AAPL,NVDA,MSFT,TSLA,AMD"
# Liquid, volatile names. The default book when aggression is normal or high.
DEFAULT_WATCHLIST = (
    "SPY,QQQ,IWM,AAPL,NVDA,MSFT,TSLA,AMD,META,AMZN,GOOGL,"
    "NFLX,COIN,PLTR,SMCI,MARA,SOXL,TQQQ,ARM,AVGO"
)

# Profile fields that an environment variable can override.
# signals: how loose a setup has to be before it counts.
PROFILES = {
    "low": {
        "max_position_pct": 10,
        "max_open_positions": 4,
        "max_gross_exposure_pct": 40,
        "max_trades_per_day": 20,
        "daily_loss_limit_pct": 2,
        "cycle_minutes": 5,
        "opening_range_minutes": 30,
        "watchlist": CONSERVATIVE_WATCHLIST,
        "fallback": False,
        "reenter_when_flat": False,
        "fallback_size_factor": 0.5,
        "signals": {
            "momentum_bars": 15,
            "allow_near": False,
            "near_pct": 0.1,
            "near_size": 0.5,
            "min_rvol": 1.0,
            "min_rvol_near": 0.8,
            "extension_full": 2.0,
            "extension_near": 1.5,
            "gap_min_pct": 0.4,
            "gap_window_minutes": 20,
        },
    },
    "normal": {
        "max_position_pct": 15,
        "max_open_positions": 6,
        "max_gross_exposure_pct": 80,
        "max_trades_per_day": 25,
        "daily_loss_limit_pct": 3,
        "cycle_minutes": 2,
        "opening_range_minutes": 15,
        "watchlist": DEFAULT_WATCHLIST,
        "fallback": True,
        "reenter_when_flat": False,
        "fallback_size_factor": 0.5,
        "signals": {
            "momentum_bars": 8,
            "allow_near": True,
            "near_pct": 0.15,
            "near_size": 0.5,
            "min_rvol": 0.8,
            "min_rvol_near": 0.4,
            "extension_full": 1.5,
            "extension_near": 1.0,
            "gap_min_pct": 0.25,
            "gap_window_minutes": 30,
        },
    },
    "high": {
        "max_position_pct": 25,
        "max_open_positions": 8,
        "max_gross_exposure_pct": 150,
        "max_trades_per_day": 30,
        "daily_loss_limit_pct": 5,
        "cycle_minutes": 1,
        "opening_range_minutes": 5,
        "watchlist": DEFAULT_WATCHLIST,
        "fallback": True,
        "reenter_when_flat": True,
        "fallback_size_factor": 0.5,
        "signals": {
            "momentum_bars": 5,
            "allow_near": True,
            "near_pct": 0.25,
            "near_size": 0.5,
            "min_rvol": 0.5,
            "min_rvol_near": 0.0,
            "extension_full": 1.0,
            "extension_near": 0.6,
            "gap_min_pct": 0.15,
            "gap_window_minutes": 45,
        },
    },
}


def parse_watchlist(raw=None, default=DEFAULT_WATCHLIST):
    """Split a comma-separated symbol list. None uses the default; blanks are dropped."""
    if raw is None:
        raw = default
    return [s.strip().upper() for s in str(raw).split(",") if s.strip()]


def _blank(value):
    return value is None or str(value).strip() == ""


def _pick(env, key, default, cast):
    raw = env.get(key)
    if _blank(raw):
        return default
    return cast(str(raw).strip())


def as_clock_time(value):
    """Clock time from a time, a datetime, or 'HH:MM' text.

    `_pick` returns its default unchanged when the env var is unset. The
    fallback default is the text '10:30', and comparing that with
    datetime.time raises TypeError. Always run the result through here.
    """
    if isinstance(value, datetime):
        return value.time()
    if isinstance(value, time):
        return value
    hour, minute, *_rest = str(value).strip().split(":")
    return time(int(hour), int(minute))


def resolve_settings(env=None):
    """Profile defaults, then explicit environment overrides. `env` defaults to os.environ."""
    env = os.environ if env is None else env
    name = str(env.get("AGGRESSION") or "high").strip().lower()
    if name not in PROFILES:
        name = "high"
    profile = PROFILES[name]
    watch_raw = env.get("WATCHLIST")
    watchlist = parse_watchlist(None if _blank(watch_raw) else watch_raw, default=profile["watchlist"])
    signals = dict(profile["signals"])
    signals["opening_range_minutes"] = _pick(
        env, "OPENING_RANGE_MINUTES", profile["opening_range_minutes"], int)
    return {
        "aggression": name,
        "max_position_pct": _pick(env, "MAX_POSITION_PCT", profile["max_position_pct"], float),
        "max_open_positions": _pick(env, "MAX_OPEN_POSITIONS", profile["max_open_positions"], int),
        "max_gross_exposure_pct": _pick(
            env, "MAX_GROSS_EXPOSURE_PCT", profile["max_gross_exposure_pct"], float),
        "max_trades_per_day": _pick(env, "MAX_TRADES_PER_DAY", profile["max_trades_per_day"], int),
        "daily_loss_limit_pct": _pick(
            env, "DAILY_LOSS_LIMIT_PCT", profile["daily_loss_limit_pct"], float),
        "cycle_minutes": _pick(env, "CYCLE_MINUTES", profile["cycle_minutes"], int),
        "opening_range_minutes": signals["opening_range_minutes"],
        "watchlist": watchlist,
        "fallback": profile["fallback"],
        "reenter_when_flat": profile["reenter_when_flat"],
        "fallback_size_factor": profile["fallback_size_factor"],
        "fallback_time": as_clock_time(_pick(env, "FALLBACK_TIME", "10:30", as_clock_time)),
        "signals": signals,
    }


_S = resolve_settings()

# --- Keys ---------------------------------------------------------------
ALPACA_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_SECRET_KEY", "")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# --- Money mode ---------------------------------------------------------
# Paper unless you set LIVE_TRADING=yes-i-understand-the-risk. Anything else = paper.
LIVE = os.getenv("LIVE_TRADING", "") == "yes-i-understand-the-risk"

# --- The agent's brain --------------------------------------------------
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
MAX_TOOL_STEPS = int(os.getenv("MAX_TOOL_STEPS", "12"))

AGGRESSION = _S["aggression"]
CYCLE_MINUTES = _S["cycle_minutes"]
OPENING_RANGE_MINUTES = _S["opening_range_minutes"]
WATCHLIST = _S["watchlist"]
SIGNALS = _S["signals"]
FALLBACK = _S["fallback"]
REENTER_WHEN_FLAT = _S["reenter_when_flat"]
FALLBACK_SIZE_FACTOR = _S["fallback_size_factor"]
FALLBACK_TIME = _S["fallback_time"]

# --- Hard risk limits (enforced in code, the agent cannot override) -----
MAX_POSITION_PCT = _S["max_position_pct"]
MAX_OPEN_POSITIONS = _S["max_open_positions"]
MAX_GROSS_EXPOSURE_PCT = _S["max_gross_exposure_pct"]
MAX_TRADES_PER_DAY = _S["max_trades_per_day"]
DAILY_LOSS_LIMIT_PCT = _S["daily_loss_limit_pct"]
FLATTEN_MINUTES_BEFORE_CLOSE = int(os.getenv("FLATTEN_MINUTES_BEFORE_CLOSE", "10"))
# FINRA pattern-day-trader equity floor. Under this, a 4th day trade is blocked.
PDT_MIN_EQUITY = 25_000

# --- Dashboard ----------------------------------------------------------
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8000"))
LOG_FILE = os.getenv("LOG_FILE", "trader_log.jsonl")
