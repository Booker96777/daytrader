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
# Majors only. Thinner alts were a churn source; CRYPTO_WATCHLIST can add them back.
DEFAULT_CRYPTO_WATCHLIST = "BTC/USD,ETH/USD,SOL/USD,AVAX/USD,LINK/USD,DOGE/USD"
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


def _as_bool(value):
    """Bool from env text. "false", "0", "no", and "off" (any case) are False."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"false", "0", "no", "off"}:
        return False
    if text in {"true", "1", "yes", "on"}:
        return True
    raise ValueError(f"not a boolean: {value!r}")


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
    raw_cutoff = env.get("OR_BREAK_CUTOFF")
    if raw_cutoff is not None and str(raw_cutoff).strip().lower() in ("none", "off", "0", "false"):
        or_break_cutoff = None
    else:
        or_break_cutoff = as_clock_time(_pick(env, "OR_BREAK_CUTOFF", "12:00", as_clock_time))
    or_break_trail = _flag(env, "OR_BREAK_TRAIL", True)
    or_break_trail_arm_r = _pick(env, "OR_BREAK_TRAIL_ARM_R", 1.5, float)
    or_break_trail_offset_r = _pick(env, "OR_BREAK_TRAIL_OFFSET_R", 1.0, float)
    or_short_confirm_bars = max(1, _pick(env, "OR_SHORT_CONFIRM_BARS", 2, int))
    or_short_require_rw = _flag(env, "OR_SHORT_REQUIRE_RW", True)
    or_short_min_rw_pct = _pick(env, "OR_SHORT_MIN_RW_PCT", 0.0, float)
    signals["or_break_cutoff"] = or_break_cutoff
    signals["or_break_trail"] = or_break_trail
    signals["or_break_trail_arm_r"] = or_break_trail_arm_r
    signals["or_break_trail_offset_r"] = or_break_trail_offset_r
    signals["or_short_confirm_bars"] = or_short_confirm_bars
    signals["or_short_require_rw"] = or_short_require_rw
    signals["or_short_min_rw_pct"] = or_short_min_rw_pct
    # Equity limits stay on the aggression profile. Crypto does not inherit
    # them: a 25% stock slot and a 1-minute near-miss book are what shredded
    # the crypto account. CRYPTO_* variables are the only crypto overrides.
    # The crypto cycle also ignores CYCLE_MINUTES, so slowing stocks does
    # not slow stop checks, and speeding stocks up does not speed crypto entries.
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
        "or_break_cutoff": or_break_cutoff,
        "or_break_trail": or_break_trail,
        "or_break_trail_arm_r": or_break_trail_arm_r,
        "or_break_trail_offset_r": or_break_trail_offset_r,
        "or_short_confirm_bars": or_short_confirm_bars,
        "or_short_require_rw": or_short_require_rw,
        "or_short_min_rw_pct": or_short_min_rw_pct,
        "signals": signals,
        "crypto_enabled": _flag(env, "CRYPTO_ENABLED", True),
        # One minute so open stops are checked often. Signals use CRYPTO_BAR_MINUTES.
        "crypto_cycle_minutes": _pick(env, "CRYPTO_CYCLE_MINUTES", 1, int),
        "crypto_watchlist": crypto_watchlist,
        "crypto_max_position_pct": _pick(env, "CRYPTO_MAX_POSITION_PCT", 12, float),
        "crypto_max_open_positions": _pick(env, "CRYPTO_MAX_OPEN_POSITIONS", 3, int),
        "crypto_max_gross_exposure_pct": _pick(env, "CRYPTO_MAX_GROSS_EXPOSURE_PCT", 40, float),
        "crypto_max_trades_per_day": _pick_cap(env, "CRYPTO_MAX_TRADES_PER_DAY", 12),
        "crypto_daily_loss_limit_pct": _pick(env, "CRYPTO_DAILY_LOSS_LIMIT_PCT", 3, float),
        "crypto_entries_per_cycle": _pick(env, "CRYPTO_ENTRIES_PER_CYCLE", 1, int),
        "crypto_bar_minutes": _pick(env, "CRYPTO_BAR_MINUTES", 15, int),
        "crypto_momentum_bars": _pick(env, "CRYPTO_MOMENTUM_BARS", 8, int),
        "crypto_range_bars": _pick(env, "CRYPTO_RANGE_BARS", 20, int),
        "crypto_min_rvol": _pick(env, "CRYPTO_MIN_RVOL", 1.0, float),
        "crypto_ema_fast": _pick(env, "CRYPTO_EMA_FAST", 9, int),
        "crypto_ema_slow": _pick(env, "CRYPTO_EMA_SLOW", 20, int),
        "crypto_ema_slope_bars": _pick(env, "CRYPTO_EMA_SLOPE_BARS", 3, int),
        "crypto_min_stop_pct": _pick(env, "CRYPTO_MIN_STOP_PCT", 1.5, float),
        "crypto_max_stop_pct": _pick(env, "CRYPTO_MAX_STOP_PCT", 3.0, float),
        "crypto_atr_period": _pick(env, "CRYPTO_ATR_PERIOD", 14, int),
        "crypto_atr_mult": _pick(env, "CRYPTO_ATR_MULT", 1.5, float),
        "crypto_min_reward_risk": _pick(env, "CRYPTO_MIN_REWARD_RISK", 2.0, float),
        "crypto_target_r": _pick(env, "CRYPTO_TARGET_R", 2.5, float),
        "crypto_min_target_pct": _pick(env, "CRYPTO_MIN_TARGET_PCT", 2.5, float),
        "crypto_taker_fee_pct": _pick(env, "CRYPTO_TAKER_FEE_PCT", 0.25, float),
        "crypto_spread_buffer_pct": _pick(env, "CRYPTO_SPREAD_BUFFER_PCT", 0.10, float),
        "crypto_max_spread_pct": _pick(env, "CRYPTO_MAX_SPREAD_PCT", 0.20, float),
        "crypto_trail_arm_pct": _pick(env, "CRYPTO_TRAIL_ARM_PCT", 1.25, float),
        "crypto_cooldown_minutes": _pick(env, "CRYPTO_COOLDOWN_MINUTES", 30, int),
        "crypto_stop_limit_band_pct": _pick(env, "CRYPTO_STOP_LIMIT_BAND_PCT", 0.5, float),
        "crypto_require_trend": _pick(env, "CRYPTO_REQUIRE_TREND", True, _as_bool),
    }


_S = resolve_settings()

# --- Keys ---------------------------------------------------------------
ALPACA_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_SECRET_KEY", "")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")
XAI_KEY = os.getenv("XAI_API_KEY", "")

# --- Money mode ---------------------------------------------------------
# Paper unless you set LIVE_TRADING=yes-i-understand-the-risk. Anything else = paper.
LIVE = os.getenv("LIVE_TRADING", "") == "yes-i-understand-the-risk"

# --- The agent's brain --------------------------------------------------
# LLM_PROVIDER picks the stock agent's model API: "anthropic" (default) or "xai" (Grok).
LLM_PROVIDER = (os.getenv("LLM_PROVIDER", "") or "anthropic").strip().lower()
XAI_BASE_URL = os.getenv("XAI_BASE_URL", "https://api.x.ai/v1")
# "responses" is xAI's primary API; "chat" is the deprecated /chat/completions.
XAI_API_MODE = os.getenv("XAI_API_MODE", "responses").strip().lower()
XAI_MODEL = os.getenv("XAI_MODEL", "grok-4.7")
# MODEL is the model name for whichever provider is active.
MODEL = XAI_MODEL if LLM_PROVIDER in ("xai", "grok", "x.ai") else os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
# Output budget per model call. Grok reasoning tokens count toward it, so it is larger.
MAX_OUTPUT_TOKENS = int(os.getenv("MAX_OUTPUT_TOKENS", "8000" if LLM_PROVIDER in ("xai", "grok", "x.ai") else "2000"))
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
OR_BREAK_CUTOFF = _S["or_break_cutoff"]
OR_BREAK_TRAIL = _S["or_break_trail"]
OR_BREAK_TRAIL_ARM_R = _S["or_break_trail_arm_r"]
OR_BREAK_TRAIL_OFFSET_R = _S["or_break_trail_offset_r"]
OR_SHORT_CONFIRM_BARS = _S["or_short_confirm_bars"]
OR_SHORT_REQUIRE_RW = _S["or_short_require_rw"]
OR_SHORT_MIN_RW_PCT = _S["or_short_min_rw_pct"]

# --- Hard risk limits (enforced in code, the agent cannot override) -----
MAX_POSITION_PCT = _S["max_position_pct"]
MAX_OPEN_POSITIONS = _S["max_open_positions"]
MAX_GROSS_EXPOSURE_PCT = _S["max_gross_exposure_pct"]
MAX_TRADES_PER_DAY = _S["max_trades_per_day"]
DAILY_LOSS_LIMIT_PCT = _S["daily_loss_limit_pct"]
FLATTEN_MINUTES_BEFORE_CLOSE = int(os.getenv("FLATTEN_MINUTES_BEFORE_CLOSE", "10"))

# --- Crypto book (24/7, long-only, own loop) ----------------------------
# On unless CRYPTO_ENABLED is explicitly false/0/off. The cycle is 1 minute
# so stops are watched between 15-minute signal bars. It does not follow
# AGGRESSION or CYCLE_MINUTES. Size, slots, and the daily loss halt are
# crypto-only too: MAX_POSITION_PCT and DAILY_LOSS_LIMIT_PCT do not apply.
CRYPTO_ENABLED = _S["crypto_enabled"]
CRYPTO_CYCLE_MINUTES = _S["crypto_cycle_minutes"]
CRYPTO_WATCHLIST = _S["crypto_watchlist"]
CRYPTO_MAX_POSITION_PCT = _S["crypto_max_position_pct"]
CRYPTO_MAX_OPEN_POSITIONS = _S["crypto_max_open_positions"]
CRYPTO_MAX_GROSS_EXPOSURE_PCT = _S["crypto_max_gross_exposure_pct"]
CRYPTO_MAX_TRADES_PER_DAY = _S["crypto_max_trades_per_day"]
CRYPTO_DAILY_LOSS_LIMIT_PCT = _S["crypto_daily_loss_limit_pct"]
CRYPTO_ENTRIES_PER_CYCLE = _S["crypto_entries_per_cycle"]
CRYPTO_BAR_MINUTES = _S["crypto_bar_minutes"]
CRYPTO_MOMENTUM_BARS = _S["crypto_momentum_bars"]
CRYPTO_RANGE_BARS = _S["crypto_range_bars"]
CRYPTO_MIN_RVOL = _S["crypto_min_rvol"]
CRYPTO_EMA_FAST = _S["crypto_ema_fast"]
CRYPTO_EMA_SLOW = _S["crypto_ema_slow"]
CRYPTO_EMA_SLOPE_BARS = _S["crypto_ema_slope_bars"]
CRYPTO_MIN_STOP_PCT = _S["crypto_min_stop_pct"]
CRYPTO_MAX_STOP_PCT = _S["crypto_max_stop_pct"]
CRYPTO_ATR_PERIOD = _S["crypto_atr_period"]
CRYPTO_ATR_MULT = _S["crypto_atr_mult"]
CRYPTO_MIN_REWARD_RISK = _S["crypto_min_reward_risk"]
CRYPTO_TARGET_R = _S["crypto_target_r"]
CRYPTO_MIN_TARGET_PCT = _S["crypto_min_target_pct"]
CRYPTO_TAKER_FEE_PCT = _S["crypto_taker_fee_pct"]
CRYPTO_SPREAD_BUFFER_PCT = _S["crypto_spread_buffer_pct"]
CRYPTO_MAX_SPREAD_PCT = _S["crypto_max_spread_pct"]
CRYPTO_TRAIL_ARM_PCT = _S["crypto_trail_arm_pct"]
CRYPTO_COOLDOWN_MINUTES = _S["crypto_cooldown_minutes"]
CRYPTO_STOP_LIMIT_BAND_PCT = _S["crypto_stop_limit_band_pct"]
# Set CRYPTO_REQUIRE_TREND=false to let crypto longs through without the uptrend check.
CRYPTO_REQUIRE_TREND = _S["crypto_require_trend"]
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

# --- Event blackout (new stock entries only) -----------------------------
# Skips NEW stock entries around scheduled macro releases (FOMC decision and
# press conference, FOMC minutes, CPI, jobs/NFP, PCE) and, per symbol, on a
# stock's earnings date. Exits, stops, trails, and flattening are never touched.
# EVENT_BLACKOUT_ENABLED=false turns both checks off.
EVENT_BLACKOUT_ENABLED = _flag(os.environ, "EVENT_BLACKOUT_ENABLED", True)
# Minutes before and after each macro release. FOMC decisions also cover the
# 2:30 PM ET press conference (1:45 PM to 2:45 PM ET by default).
MACRO_BLACKOUT_MINUTES = _pick(os.environ, "MACRO_BLACKOUT_MINUTES", 15, int)
# Ad-hoc macro events without a code change: "ISM@2027-01-05T10:00;JOLTS@2027-01-06 10:00"
# (naive times are ET), or a JSON list of strings / {"label","time"} /
# {"label","start","end"} objects.
MACRO_BLACKOUT_EVENTS = os.getenv("MACRO_BLACKOUT_EVENTS", "")
EARNINGS_BLACKOUT_ENABLED = _flag(os.environ, "EARNINGS_BLACKOUT_ENABLED", True)
# Manual earnings dates, which replace the lookup for that symbol:
# EARNINGS_BLACKOUT_OVERRIDES=NVDA:2027-02-24,AAPL:2027-01-29
EARNINGS_BLACKOUT_OVERRIDES = os.getenv("EARNINGS_BLACKOUT_OVERRIDES", "")
# Also skip the next trading day after a report (after-close releases gap the next morning).
EARNINGS_BLACKOUT_NEXT_DAY = _flag(os.environ, "EARNINGS_BLACKOUT_NEXT_DAY", False)
# Public stockanalysis.com lookup, at most once per symbol per ET day, in the background.
EARNINGS_LOOKUP_ENABLED = _flag(os.environ, "EARNINGS_LOOKUP_ENABLED", True)
EARNINGS_LOOKUP_TIMEOUT_SECONDS = _pick(os.environ, "EARNINGS_LOOKUP_TIMEOUT_SECONDS", 5, float)

# --- Dashboard ----------------------------------------------------------
DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8000"))
LOG_FILE = os.getenv("LOG_FILE", "trader_log.jsonl")
# Closed trades tagged with the setup that opened them. Same atomic-JSON idea
# as CRYPTO_STATE_FILE. Override the path in tests or on Railway.
SETUP_PNL_FILE = os.getenv("SETUP_PNL_FILE", "setup_pnl.json")


def crypto_signal_params():
    """Long-only crypto setup knobs. Read at call time so tests can patch them.

    These do not follow the equity SIGNALS profile. Near-misses stay off.
    """
    return {
        "bar_minutes": CRYPTO_BAR_MINUTES,
        "momentum_bars": CRYPTO_MOMENTUM_BARS,
        "rolling_range_bars": CRYPTO_RANGE_BARS,
        "min_rvol": CRYPTO_MIN_RVOL,
        "ema_fast": CRYPTO_EMA_FAST,
        "ema_slow": CRYPTO_EMA_SLOW,
        "ema_slope_bars": CRYPTO_EMA_SLOPE_BARS,
        "min_stop_pct": CRYPTO_MIN_STOP_PCT,
        "max_stop_pct": CRYPTO_MAX_STOP_PCT,
        "atr_period": CRYPTO_ATR_PERIOD,
        "atr_mult": CRYPTO_ATR_MULT,
        "min_reward_risk": CRYPTO_MIN_REWARD_RISK,
        "target_r": CRYPTO_TARGET_R,
        "min_target_pct": CRYPTO_MIN_TARGET_PCT,
        "taker_fee_pct": CRYPTO_TAKER_FEE_PCT,
        "spread_buffer_pct": CRYPTO_SPREAD_BUFFER_PCT,
        "max_spread_pct": CRYPTO_MAX_SPREAD_PCT,
        "require_trend": CRYPTO_REQUIRE_TREND,
        "allow_near": False,
    }


def crypto_limits():
    """Dashboard and status payload for the crypto book."""
    return {
        "max_position_pct": CRYPTO_MAX_POSITION_PCT,
        "max_positions": CRYPTO_MAX_OPEN_POSITIONS,
        "gross_pct": CRYPTO_MAX_GROSS_EXPOSURE_PCT,
        "max_trades": CRYPTO_MAX_TRADES_PER_DAY,
        "daily_loss_pct": CRYPTO_DAILY_LOSS_LIMIT_PCT,
        "entries_per_cycle": CRYPTO_ENTRIES_PER_CYCLE,
        "min_notional": CRYPTO_MIN_NOTIONAL,
        "bar_minutes": CRYPTO_BAR_MINUTES,
        "cooldown_minutes": CRYPTO_COOLDOWN_MINUTES,
        "min_stop_pct": CRYPTO_MIN_STOP_PCT,
        "max_stop_pct": CRYPTO_MAX_STOP_PCT,
        "min_reward_risk": CRYPTO_MIN_REWARD_RISK,
        "target_r": CRYPTO_TARGET_R,
        "min_target_pct": CRYPTO_MIN_TARGET_PCT,
        "trail_arm_pct": CRYPTO_TRAIL_ARM_PCT,
        "taker_fee_pct": CRYPTO_TAKER_FEE_PCT,
    }


def round_trip_cost_pct():
    """Taker fee each side plus a spread buffer, in percent."""
    return 2 * float(CRYPTO_TAKER_FEE_PCT) + float(CRYPTO_SPREAD_BUFFER_PCT)
