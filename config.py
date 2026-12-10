"""All settings live here. Values come from the .env file so keys never sit in code."""
import os
from dotenv import load_dotenv

load_dotenv()


def _f(name, default):
    return float(os.getenv(name, default))


def _i(name, default):
    return int(os.getenv(name, default))


# --- Keys ---------------------------------------------------------------
ALPACA_KEY = os.getenv("ALPACA_API_KEY", "")
ALPACA_SECRET = os.getenv("ALPACA_SECRET_KEY", "")
ANTHROPIC_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# --- Money mode ---------------------------------------------------------
# Paper unless you set LIVE_TRADING=yes-i-understand-the-risk. Anything else = paper.
LIVE = os.getenv("LIVE_TRADING", "") == "yes-i-understand-the-risk"

# --- The agent's brain --------------------------------------------------
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
CYCLE_MINUTES = _i("CYCLE_MINUTES", 5)          # how often the agent wakes up
MAX_TOOL_STEPS = _i("MAX_TOOL_STEPS", 12)       # tool calls allowed per cycle

# --- What it may trade --------------------------------------------------
# Liquid names the cycle can scan in one batched data request. Override with WATCHLIST.
DEFAULT_WATCHLIST = "SPY,QQQ,IWM,AAPL,NVDA,MSFT,TSLA,AMD"


def parse_watchlist(raw=None, default=DEFAULT_WATCHLIST):
    """Split a comma-separated symbol list. None uses the default; blanks are dropped."""
    if raw is None:
        raw = default
    return [s.strip().upper() for s in str(raw).split(",") if s.strip()]


WATCHLIST = parse_watchlist(os.getenv("WATCHLIST"))

# --- Hard risk limits (enforced in code, the agent cannot override) -----
MAX_POSITION_PCT = _f("MAX_POSITION_PCT", 10)   # max % of equity in one symbol (long or short)
MAX_OPEN_POSITIONS = _i("MAX_OPEN_POSITIONS", 4)
MAX_TRADES_PER_DAY = _i("MAX_TRADES_PER_DAY", 20)
DAILY_LOSS_LIMIT_PCT = _f("DAILY_LOSS_LIMIT_PCT", 2)  # stop for the day after -2%
FLATTEN_MINUTES_BEFORE_CLOSE = _i("FLATTEN_MINUTES_BEFORE_CLOSE", 10)
# Gross long + short exposure, so several names can't stack past the per-name cap.
MAX_GROSS_EXPOSURE_PCT = MAX_POSITION_PCT * MAX_OPEN_POSITIONS
# FINRA pattern-day-trader equity floor. Under this, a 4th day trade is blocked.
PDT_MIN_EQUITY = 25_000

# --- Dashboard ----------------------------------------------------------
DASHBOARD_PORT = _i("DASHBOARD_PORT", 8000)
LOG_FILE = os.getenv("LOG_FILE", "trader_log.jsonl")
