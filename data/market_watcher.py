"""
data/market_watcher.py — Finds the current live crypto Up/Down market.

Queries the _market_queue DB table (populated by the crawler) to find
the soonest-resolving active Up/Down market per asset, then fetches
live prices from the CLOB API.

Key design: markets are fetched and cached. The cache is invalidated
whenever the TTL expires OR when a market's end_time has passed.
"""
import time
import logging
import requests

import shared.config as cfg
from shared.db import get_conn

log = logging.getLogger(__name__)

CLOB_URL  = "https://clob.polymarket.com"
GAMMA_URL = "https://gamma-api.polymarket.com"
SESS      = requests.Session()
SESS.headers["User-Agent"] = "polymarket-bot2/1.0"

# Asset keyword mapping
ASSET_KEYWORDS = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "eth"],
    "SOL": ["solana", "sol"],
}

# In-memory cache: { asset: market_dict }
_cache: dict[str, dict] = {}


def _classify_asset(question: str) -> str | None:
    q = question.lower()
    for asset, keywords in ASSET_KEYWORDS.items():
        if any(k in q for k in keywords):
            return asset
    return None


def _fetch_clob_prices(market_id: str) -> tuple[float | None, float | None]:
    """
    Fetch Up/Down prices from the CLOB API for a given conditionId.
    Returns (up_price, down_price) or (None, None) on failure.
    """
    try:
        r = SESS.get(f"{CLOB_URL}/markets/{market_id}", timeout=8)
        if r.status_code != 200:
            return None, None
        m = r.json()
        up_price = down_price = None
        for token in m.get("tokens", []):
            outcome = str(token.get("outcome", "")).lower()
            price   = token.get("price")
            if price is not None:
                if "up" in outcome:
                    up_price = float(price)
                elif "down" in outcome:
                    down_price = float(price)
        return up_price, down_price
    except Exception as e:
        log.debug("[MarketWatcher] CLOB price fetch failed for %s: %s", market_id[:12], e)
        return None, None


def fetch_live_markets() -> dict[str, dict]:
    """
    Find the soonest-resolving active Up/Down market per asset from the DB queue.
    Returns { "BTC": market_dict, "ETH": ..., "SOL": ... }

    Prefers the market with the shortest window that still has
    at least MIN_SECS_BEFORE_RESOL remaining — matching the original
    high-frequency design intent.
    """
    now    = time.time()
    result = {}

    try:
        conn = get_conn()
        # Pick the soonest-ending active market per asset
        rows = conn.execute("""
            SELECT market_id, question, asset, end_ts
            FROM _market_queue
            WHERE closed = 0
              AND end_ts > ?
              AND end_ts > ?
            ORDER BY asset, end_ts ASC
        """, (now, now + cfg.MIN_SECS_BEFORE_RESOL)).fetchall()
        conn.close()
    except Exception as e:
        log.error("[MarketWatcher] DB query failed: %s", e)
        return {}

    # Take the soonest per asset
    seen: set[str] = set()
    for row in rows:
        asset = row["asset"]
        if asset in seen or asset not in cfg.TARGET_ASSETS:
            continue
        seen.add(asset)

        market_id  = row["market_id"]
        end_time   = float(row["end_ts"])
        question   = row["question"] or ""

        up_price, down_price = _fetch_clob_prices(market_id)

        result[asset] = {
            "market_id":          market_id,
            "question":           question,
            "asset":              asset,
            "end_time":           end_time,
            "seconds_left":       end_time - now,
            "volume":             0.0,
            "outcome_up_price":   up_price,
            "outcome_down_price": down_price,
            "fetched_at":         now,
        }

        log.debug("[MarketWatcher] %s → %s | %.0fs left | up=%.3f down=%.3f",
                  asset, question[:50], end_time - now,
                  up_price or 0, down_price or 0)

    return result


def get_market(asset: str, force_refresh: bool = False) -> dict | None:
    """
    Returns the current live market for the given asset, with caching.
    Returns None if no live market found or cache is stale.

    The returned dict includes 'fetched_at' which the pipeline guard
    uses to enforce MARKET_DATA_TTL.
    """
    global _cache
    now = time.time()

    cached = _cache.get(asset)
    if cached and not force_refresh:
        # Invalidate if TTL exceeded
        if now - cached["fetched_at"] > cfg.MARKET_DATA_TTL:
            log.debug("[MarketWatcher] Cache expired for %s, refreshing", asset)
        # Invalidate if market has resolved
        elif cached["end_time"] <= now:
            log.debug("[MarketWatcher] Market resolved for %s, refreshing", asset)
        else:
            return cached

    # Fetch fresh
    fresh = fetch_live_markets()
    # Update cache for all assets
    _cache = {a: fresh[a] for a in fresh}

    market = _cache.get(asset)
    if not market:
        log.info("[MarketWatcher] No live 5-min market found for %s", asset)
    else:
        log.info("[MarketWatcher] %s market found | %.0fs left | vol=$%.0f",
                 asset, market["seconds_left"], market["volume"])
    return market
