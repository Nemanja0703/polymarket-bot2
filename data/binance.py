"""
data/binance.py — Binance public API candle fetcher.

Fetches OHLCV candles for BTC, ETH, SOL.
No API key needed for public market data.

Used for Gate 3 (momentum confirmation):
  - Is the current candle trending in the same direction as the copy trade?
  - Is there a consecutive opposing candle pattern that overrides the signal?

Each fetch is timestamped for TTL enforcement.
"""
import time
import logging
import requests

import shared.config as cfg

log = logging.getLogger(__name__)

SESS = requests.Session()
SESS.headers["User-Agent"] = "polymarket-bot2/1.0"

# Binance symbol mapping
SYMBOLS = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
}

# Binance interval strings for each TF variant (minutes → Binance string)
INTERVAL_MAP = {
    5:  "5m",
    10: "15m",   # Binance has no 10m — use 15m as closest
    15: "15m",
    30: "30m",
    60: "1h",
}

# In-memory cache: { (asset, tf_minutes): { candles, fetched_at } }
_candle_cache: dict[tuple, dict] = {}


def _get_interval(tf_minutes: int) -> str:
    return INTERVAL_MAP.get(tf_minutes, "5m")


def fetch_candles(asset: str, tf_minutes: int, n: int = 10) -> list[dict] | None:
    """
    Fetch the last `n` completed candles for the given asset and timeframe.
    Returns list of candle dicts: { ts, open, high, low, close, volume }
    Returns None on failure.
    """
    symbol   = SYMBOLS.get(asset)
    interval = _get_interval(tf_minutes)
    if not symbol:
        log.error("[Binance] Unknown asset: %s", asset)
        return None

    try:
        r = SESS.get(
            f"{cfg.BINANCE_BASE_URL}/api/v3/klines",
            params={
                "symbol":   symbol,
                "interval": interval,
                "limit":    n + 1,   # fetch n+1, drop last (may be incomplete)
            },
            timeout=8,
        )
        r.raise_for_status()
        raw = r.json()
    except Exception as e:
        log.error("[Binance] Fetch failed (%s %sm): %s", asset, tf_minutes, e)
        return None

    # Parse candles — drop the last (currently forming) candle
    candles = []
    for k in raw[:-1]:
        candles.append({
            "ts":     int(k[0]) // 1000,   # seconds
            "open":   float(k[1]),
            "high":   float(k[2]),
            "low":    float(k[3]),
            "close":  float(k[4]),
            "volume": float(k[5]),
        })

    return candles[-n:]   # last n completed candles


def get_candles(asset: str, tf_minutes: int, force_refresh: bool = False) -> dict | None:
    """
    Returns candle data with caching and TTL enforcement.
    Returns dict: { candles: [...], fetched_at: float }
    Returns None if fetch fails or cache is expired and refetch fails.
    """
    key   = (asset, tf_minutes)
    now   = time.time()
    cached = _candle_cache.get(key)

    if cached and not force_refresh:
        if now - cached["fetched_at"] <= cfg.CANDLE_TTL:
            return cached

    candles = fetch_candles(asset, tf_minutes)
    if candles is None:
        log.warning("[Binance] Using stale candles for %s %sm (fetch failed)", asset, tf_minutes)
        return cached   # caller must check freshness via fetched_at

    result = {"candles": candles, "fetched_at": now}
    _candle_cache[key] = result
    return result


def get_momentum(asset: str, tf_minutes: int) -> dict | None:
    """
    Evaluates current price momentum for Gate 3.

    Returns dict:
    {
        "direction":    "UP" | "DOWN" | "FLAT",
        "strength":     float (0.0 – 1.0),
        "consecutive":  int   (consecutive same-direction candles),
        "last_close":   float,
        "fetched_at":   float,
    }

    Direction logic:
      - Look at last 3 completed candles
      - If 2+ closed higher than they opened → UP
      - If 2+ closed lower than they opened → DOWN
      - Otherwise → FLAT
    """
    data = get_candles(asset, tf_minutes)
    if not data or not data.get("candles"):
        return None

    candles    = data["candles"]
    fetched_at = data["fetched_at"]

    if len(candles) < 3:
        return {
            "direction":   "FLAT",
            "strength":    0.0,
            "consecutive": 0,
            "last_close":  candles[-1]["close"] if candles else 0,
            "fetched_at":  fetched_at,
            "tf_minutes":  tf_minutes,
        }

    last3    = candles[-3:]
    bullish  = sum(1 for c in last3 if c["close"] > c["open"])
    bearish  = sum(1 for c in last3 if c["close"] < c["open"])

    if bullish >= 2:
        direction = "UP"
        strength  = bullish / 3
    elif bearish >= 2:
        direction = "DOWN"
        strength  = bearish / 3
    else:
        direction = "FLAT"
        strength  = 0.0

    # Count consecutive same-direction candles (from most recent)
    consecutive = 0
    for c in reversed(candles):
        if direction == "UP" and c["close"] > c["open"]:
            consecutive += 1
        elif direction == "DOWN" and c["close"] < c["open"]:
            consecutive += 1
        else:
            break

    return {
        "direction":   direction,
        "strength":    round(strength, 2),
        "consecutive": consecutive,
        "last_close":  candles[-1]["close"],
        "fetched_at":  fetched_at,
        "tf_minutes":  tf_minutes,
    }
