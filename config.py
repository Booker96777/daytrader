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
# Liquid USD pairs Alpaca paper trading accepts as BTC/USD (slash, not BTCUSD).
# Both the trading API and the crypto market-data API use this form.
DEFAULT_CRYPTO_WATCHLIST = (
    "BTC/USD,ETH/USD,SOL/USD,DOGE/USD,AVAX/USD,LINK/USD,"
    "LTC/USD,BCH/USD,UNI/USD,AAVE/USD,XRP/USD,DOT/USD"
)
_CRYPTO_QUOTES = ("USD", "USDT", "USDC")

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
            "rolling_range_bars": 60,
        },
        "crypto_max_trades_per_day": 20,
        "crypto_entries_per_cycle": 1,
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
            "rolling_range_bars": 45,
        },
        "crypto_max_trades_per_day": 25,
        "crypto_entries_per_cycle": 1,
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
            "rolling_range_bars": 30,
        },
        # 0 is unlimited. High runs all weekend; a 30-open cap stalls it in under an hour.
        "crypto_max_trades_per_day": 0,
        "crypto_entries_per_cycle": 2,
    },
}


def parse_watchlist(raw=None, default=DEFAULT_WATCHLIST):
    """Split a comma-separated symbol list. None uses the default; blanks are dropped."""
    if raw is None:
        raw = default
    return [s.strip().upper() for s in str(raw).split(",") if s.strip()]


def normalize_crypto_symbol(symbol):
    """Alpaca trading and crypto data both want BTC/USD.

    BTCUSD, BTC-USD, and btc/usd are accepted as input and stored as BTC/USD.
    Equity tickers (AAPL) are returned unchanged and fail is_crypto_symbol.
    """
    raw = str(symbol or "").strip().upper().replace(" ", "").replace("-", "/")
    if not raw:
        return ""
    if "/" in raw:
        base, quote = raw.split("/", 1)
        if not base or not quote:
            return ""
        return f"{base}/{quote}"
    for quote in _CRYPTO_QUOTES:
        if raw.endswith(quote) and len(raw) > len(quote):
            return f"{raw[:-len(quote)]}/{quote}"
    return raw


def is_crypto_symbol(symbol):
    norm = normalize_crypto_symbol(symbol)
    if "/" not in norm:
        return False
    base, quote = norm.split("/", 1)
    return bool(base) and quote in _CRYPTO_QUOTES


def is_crypto_position(pos):
    """True for an Alpaca crypto position. Trust asset_class, then the symbol."""
    if not pos:
        return False
    asset_class = pos.get("asset_class")
    if asset_class is not None and str(asset_class).strip() and str(asset_class).lower() != "none":
        return str(asset_class).lower() in {"crypto", "crypto_perp"}
    return is_crypto_symbol(pos.get("symbol", ""))


def parse_crypto_watchlist(raw=None, default=DEFAULT_CRYPTO_WATCHLIST):
    """Comma-separated crypto pairs. Non-crypto tokens are dropped. Order is kept."""
    if raw is None:
        raw = default
    out = []
    for part in str(raw).split(","):
        sym = normalize_crypto_symbol(part)
        if sym and is_crypto_symbol(sym) and sym not in out:
            out.append(sym)
    return out


def _blank(value):
    return value is None or str(value).strip() == ""


def _flag(env, key, default):
    raw = env.get(key)
    if _blank(raw):
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _pick(env, key, default, cast):
    raw = env.get(key)
    if _blank(raw):
        return default
    return cast(str(raw).strip())


def _pick_cap(env, key, default):
    """Daily open cap. 0, negative, none, and unlimited all mean no cap."""
    raw = env.get(key)
    if _blank(raw):
        try:
            default = int(default)
        except (TypeError, ValueError):
            return 0
        return default if default > 0 else 0
    text = str(raw).strip().lower()
    if text in {"none", "unlimited", "inf", "infinity"}:
        return 0
    try:
        value = int(text)
    except ValueError:
        try:
            value = int(float(text))
        except ValueError:
            return 0
    return value if value > 0 else 0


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
    # Crypto uses the same size envelope. An explicit MAX_POSITION_PCT,
    # MAX_OPEN_POSITIONS, MAX_GROSS_EXPOSURE_PCT, or DAILY_LOSS_LIMIT_PCT
    # applies to both books unless the matching CRYPTO_* variable is set.
    # The daily open cap does not: high is unlimited, and only
    # CRYPTO_MAX_TRADES_PER_DAY sets a crypto cap. The crypto cycle follows
    # the aggression profile, not CYCLE_MINUTES, so slowing stocks does not
    # slow the 24/7 book.
    max_position_pct = _pick(env, "MAX_POSITION_PCT", profile["max_position_pct"], float)
    max_open_positions = _pick(env, "MAX_OPEN_POSITIONS", profile["max_open_positions"], int)
    max_gross = _pick(env, "MAX_GROSS_EXPOSURE_PCT", profile["max_gross_exposure_pct"], float)
    max_trades = _pick(env, "MAX_TRADES_PER_DAY", profile["max_trades_per_day"], int)
    daily_loss = _pick(env, "DAILY_LOSS_LIMIT_PCT", profile["daily_loss_limit_pct"], float)
    crypto_raw = env.get("CRYPTO_WATCHLIST")
    crypto_watchlist = parse_crypto_watchlist(None if _blank(crypto_raw) else crypto_raw)
    return {
        "aggression": name,
        "max_position_pct": max_position_pct,
        "max_open_positions": max_open_positions,
        "max_gross_exposure_pct": max_gross,
        "max_trades_per_day": max_trades,
        "daily_loss_limit_pct": daily_loss,
        "cycle_minutes": _pick(env, "CYCLE_MINUTES", profile["cycle_minutes"], int),
        "opening_range_minutes": signals["opening_range_minutes"],
        "watchlist": watchlist,
        "fallback": profile["fallback"],
        "reenter_when_flat": profile["reenter_when_flat"],
        "fallback_size_factor": profile["fallback_size_factor"],
        "fallback_time": as_clock_time(_pick(env, "FALLBACK_TIME", "10:30", as_clock_time)),
        "signals": signals,
        "crypto_enabled": _flag(env, "CRYPTO_ENABLED", True),
        "crypto_cycle_minutes": _pick(env, "CRYPTO_CYCLE_MINUTES", profile["cycle_minutes"], int),
        "crypto_watchlist": crypto_watchlist,
        "crypto_max_position_pct": _pick(env, "CRYPTO_MAX_POSITION_PCT", max_position_pct, float),
        "crypto_max_open_positions": _pick(env, "CRYPTO_MAX_OPEN_POSITIONS", max_open_positions, int),
        "crypto_max_gross_exposure_pct": _pick(env, "CRYPTO_MAX_GROSS_EXPOSURE_PCT", max_gross, float),
        "crypto_max_trades_per_day": _pick_cap(
            env, "CRYPTO_MAX_TRADES_PER_DAY", profile["crypto_max_trades_per_day"]),
        "crypto_daily_loss_limit_pct": _pick(env, "CRYPTO_DAILY_LOSS_LIMIT_PCT", daily_loss, float),
        "crypto_entries_per_cycle": _pick(
            env, "CRYPTO_ENTRIES_PER_CYCLE", profile["crypto_entries_per_cycle"], int),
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

# --- Crypto book (24/7, long-only, own loop) ----------------------------
# On unless CRYPTO_ENABLED is explicitly false/0/off. Cycle length tracks the
# aggression profile (1 minute on high) unless CRYPTO_CYCLE_MINUTES is set.
CRYPTO_ENABLED = _S["crypto_enabled"]
CRYPTO_CYCLE_MINUTES = _S["crypto_cycle_minutes"]
CRYPTO_WATCHLIST = _S["crypto_watchlist"]
CRYPTO_MAX_POSITION_PCT = _S["crypto_max_position_pct"]
CRYPTO_MAX_OPEN_POSITIONS = _S["crypto_max_open_positions"]
CRYPTO_MAX_GROSS_EXPOSURE_PCT = _S["crypto_max_gross_exposure_pct"]
CRYPTO_MAX_TRADES_PER_DAY = _S["crypto_max_trades_per_day"]
CRYPTO_DAILY_LOSS_LIMIT_PCT = _S["crypto_daily_loss_limit_pct"]
CRYPTO_ENTRIES_PER_CYCLE = _S["crypto_entries_per_cycle"]
# Alpaca rejects crypto orders under $1 notional. The asset's own min qty still applies.
CRYPTO_MIN_NOTIONAL = float(os.getenv("CRYPTO_MIN_NOTIONAL", "1") or 1)
# Headroom so a market buy is not rejected for fees or a tick of slippage.
# 0.5 means half a percent. Applied only when the account snapshot has USD cash.
CRYPTO_CASH_BUFFER_PCT = float(os.getenv("CRYPTO_CASH_BUFFER_PCT", "0.5") or 0)
# How often to emit the equity / cash / P&L line. 0 logs every crypto cycle.
CRYPTO_ACCOUNT_LOG_MINUTES = int(os.getenv("CRYPTO_ACCOUNT_LOG_MINUTES", "5") or 0)
CRYPTO_STATE_FILE = os.getenv("CRYPTO_STATE_FILE", "crypto_state.json")
# FINRA pattern-day-trader equity floor. Under this, a 4th day trade is blocked.
PDT_MIN_EQUITY = 25_000

# --- Dashboard ----------------------------------------------------------
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8000"))
LOG_FILE = os.getenv("LOG_FILE", "trader_log.jsonl")
