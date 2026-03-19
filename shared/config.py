"""
config.py — single source of truth for all env vars
All modules import from here. Never read os.environ directly elsewhere.
"""
import os
from dotenv import load_dotenv

load_dotenv()

def _f(key, default): return float(os.getenv(key, default))
def _i(key, default): return int(os.getenv(key, default))
def _s(key, default=""): return os.getenv(key, default).strip()
def _b(key, default="false"): return os.getenv(key, default).strip().lower() == "true"

# API keys
ANTHROPIC_API_KEY       = _s("ANTHROPIC_API_KEY")
POLYMARKET_PRIVATE_KEY  = _s("POLYMARKET_PRIVATE_KEY")

# Discovery
QUALITY_FILTERS_ENABLED = _b("QUALITY_FILTERS_ENABLED", "false")
MIN_WIN_RATE            = _f("MIN_WIN_RATE", "0.62")
MIN_TRADES              = _i("MIN_TRADES", "50")
MIN_CONSISTENCY_INDEX   = _f("MIN_CONSISTENCY_INDEX", "0.12")
MAX_COLD_STREAK         = _i("MAX_COLD_STREAK", "4")
MIN_RECENCY_ALIGNMENT   = _f("MIN_RECENCY_ALIGNMENT", "-0.05")
MIN_ASSET_WIN_RATE      = _f("MIN_ASSET_WIN_RATE", "0.60")
MIN_SIZE_CONVICTION     = _f("MIN_SIZE_CONVICTION", "0.0")
MIN_COMPOSITE_SCORE     = _f("MIN_COMPOSITE_SCORE", "0.72")

TIER1_MIN_SCORE         = _f("TIER1_MIN_SCORE", "0.82")
TIER2_MIN_SCORE         = _f("TIER2_MIN_SCORE", "0.72")
TIER2_MAX_SCORE         = _f("TIER2_MAX_SCORE", "0.81")

# Staleness
MARKET_DATA_TTL         = _i("MARKET_DATA_TTL_SECONDS", "90")
HOLDER_DATA_TTL         = _i("HOLDER_DATA_TTL_SECONDS", "60")
WALLET_SCORE_TTL_HOURS  = _i("WALLET_SCORE_TTL_HOURS", "6")
CANDLE_TTL              = _i("CANDLE_TTL_SECONDS", "30")
CLAUDE_EVAL_TTL         = _i("CLAUDE_EVAL_TTL_SECONDS", "45")
PIPELINE_BUDGET         = _i("PIPELINE_BUDGET_SECONDS", "90")
MIN_SECS_BEFORE_RESOL   = _i("MIN_SECONDS_BEFORE_RESOLUTION", "120")

# Gates
MIN_QUALIFIED_HOLDERS   = _i("MIN_QUALIFIED_HOLDERS", "2")
MIN_HOLDER_CONC         = _f("MIN_HOLDER_CONCENTRATION", "0.15")
CLAUDE_MIN_CONF         = _i("CLAUDE_MIN_CONFIDENCE", "7")

# Timeframe variants
TF_VARIANTS             = [int(x) for x in _s("TF_VARIANTS", "5,10,15,30,60").split(",")]

# Sizing
SIZE_TIERS = [
    (_i("SIZE_TIER_1_MAX_BAL", "29"),  _f("SIZE_TIER_1_AMOUNT", "1.00")),
    (_i("SIZE_TIER_2_MAX_BAL", "49"),  _f("SIZE_TIER_2_AMOUNT", "1.50")),
    (_i("SIZE_TIER_3_MAX_BAL", "99"),  _f("SIZE_TIER_3_AMOUNT", "2.50")),
    (_i("SIZE_TIER_4_MAX_BAL", "199"), _f("SIZE_TIER_4_AMOUNT", "5.00")),
    (_i("SIZE_TIER_5_MAX_BAL", "299"), _f("SIZE_TIER_5_AMOUNT", "8.00")),
    (_i("SIZE_TIER_6_MAX_BAL", "499"), _f("SIZE_TIER_6_AMOUNT", "12.00")),
]
SIZE_TIER_7_PCT         = _f("SIZE_TIER_7_PCT", "0.03")

# Risk
MAX_CONSEC_LOSSES       = _i("MAX_CONSECUTIVE_LOSSES", "5")
LOSS_STREAK_PAUSE_H     = _i("LOSS_STREAK_PAUSE_HOURS", "12")
DRAWDOWN_PAUSE_PCT      = _f("DRAWDOWN_PAUSE_PCT", "0.30")
DRAWDOWN_PAUSE_H        = _i("DRAWDOWN_PAUSE_HOURS", "24")
ACCOUNT_DEAD_PCT        = _f("ACCOUNT_DEAD_PCT", "0.50")

# Paper / Live
PAPER_BALANCE           = _f("PAPER_ACCOUNT_BALANCE", "20.0")
MODE                    = _s("MODE", "paper")

# Assets
TARGET_ASSETS           = [a.strip() for a in _s("TARGET_ASSETS", "BTC,ETH,SOL").split(",")]

# Binance
BINANCE_BASE_URL        = _s("BINANCE_BASE_URL", "https://api.binance.com")

# Claude
CLAUDE_MODEL            = _s("CLAUDE_MODEL", "claude-sonnet-4-6")

def get_position_size(balance: float, tier: int = 1) -> float:
    """Return dollar amount to bet given current balance."""
    if balance > 500:
        return round(balance * SIZE_TIER_7_PCT, 2)
    for max_bal, amount in SIZE_TIERS:
        if balance <= max_bal:
            if tier == 2:
                return round(amount * 0.5, 2)
            return amount
    return SIZE_TIERS[-1][1]
