"""
data/holder_scanner.py — Scans current top holders for a market.

Returns the live holder list with their positions (side, shares, size_usd)
and a freshness timestamp for TTL enforcement.

Also cross-references holders against wallet_scores to identify
which holders are qualified for copying.
"""
import time
import logging
import requests

from shared.db import get_conn
import shared.config as cfg

log = logging.getLogger(__name__)

DATA_URL = "https://data-api.polymarket.com"
SESS     = requests.Session()
SESS.headers["User-Agent"] = "polymarket-bot2/1.0"

# In-memory cache per market_id
_holder_cache: dict[str, dict] = {}


def fetch_holders(market_id: str, limit: int = 100) -> list[dict]:
    """
    Fetch current top holders for a market via the trades endpoint.
    We approximate holder positions by looking at recent BUY activity —
    wallets that bought and haven't fully sold are likely still holding.

    Returns list of dicts: { wallet, side, shares, size_usd, fetched_at }
    """
    now = time.time()

    try:
        r = SESS.get(f"{DATA_URL}/trades", params={
            "market": market_id,
            "limit":  limit,
        }, timeout=10)
        r.raise_for_status()
        trades = r.json() if isinstance(r.json(), list) else r.json().get("data", [])
    except Exception as e:
        log.error("[HolderScanner] Fetch failed for %s: %s", market_id[:12], e)
        return []

    # Aggregate by wallet — net position
    positions: dict[str, dict] = {}

    for t in trades:
        wallet = t.get("maker") or t.get("proxyWallet", "")
        if not wallet:
            continue

        side     = t.get("side", "").upper()
        outcome  = str(t.get("outcome", "")).upper()
        shares   = float(t.get("size") or 0)
        size_usd = float(t.get("usdcSize") or 0)

        # Map outcome to UP/DOWN
        if "UP" in outcome:
            direction = "UP"
        elif "DOWN" in outcome:
            direction = "DOWN"
        else:
            direction = outcome  # keep as-is for unknown

        if wallet not in positions:
            positions[wallet] = {"wallet": wallet, "up": 0, "down": 0,
                                  "up_usd": 0, "down_usd": 0}

        if side == "BUY":
            if direction == "UP":
                positions[wallet]["up"]     += shares
                positions[wallet]["up_usd"] += size_usd
            elif direction == "DOWN":
                positions[wallet]["down"]     += shares
                positions[wallet]["down_usd"] += size_usd
        elif side == "SELL":
            # Selling reduces position
            if direction == "UP":
                positions[wallet]["up"]     = max(0, positions[wallet]["up"] - shares)
            elif direction == "DOWN":
                positions[wallet]["down"]   = max(0, positions[wallet]["down"] - shares)

    # Convert to flat list, only wallets with net position > 0
    result = []
    for wallet, pos in positions.items():
        if pos["up"] > pos["down"]:
            result.append({
                "wallet":    wallet,
                "side":      "UP",
                "shares":    pos["up"],
                "size_usd":  pos["up_usd"],
                "fetched_at": now,
            })
        elif pos["down"] > pos["up"]:
            result.append({
                "wallet":    wallet,
                "side":      "DOWN",
                "shares":    pos["down"],
                "size_usd":  pos["down_usd"],
                "fetched_at": now,
            })

    # Sort by shares descending (top holders first)
    result.sort(key=lambda x: -x["shares"])
    return result


def get_qualified_holders(market_id: str, asset: str) -> dict:
    """
    Returns holder analysis for a market:
    {
        "all_holders": [...],
        "qualified_up": [...],     # holders with score >= threshold on UP side
        "qualified_down": [...],   # holders with score >= threshold on DOWN side
        "up_share_total": float,
        "down_share_total": float,
        "up_qualified_pct": float, # what % of UP shares are held by qualified wallets
        "down_qualified_pct": float,
        "consensus_side": "UP" | "DOWN" | None,
        "fetched_at": float,
    }
    """
    now     = time.time()

    # Check cache
    cached = _holder_cache.get(market_id)
    if cached and (now - cached["fetched_at"]) <= cfg.HOLDER_DATA_TTL:
        return cached

    holders = fetch_holders(market_id)

    if not holders:
        empty = {
            "all_holders": [], "qualified_up": [], "qualified_down": [],
            "up_share_total": 0, "down_share_total": 0,
            "up_qualified_pct": 0, "down_qualified_pct": 0,
            "consensus_side": None, "fetched_at": now,
        }
        _holder_cache[market_id] = empty
        return empty

    # Load wallet scores for these wallets
    wallet_addresses = [h["wallet"] for h in holders]
    conn = get_conn()
    score_rows = conn.execute(f"""
        SELECT wallet, composite_score, tier
        FROM wallet_scores
        WHERE asset IN (?, 'ALL')
          AND wallet IN ({','.join('?' * len(wallet_addresses))})
        ORDER BY
          CASE asset WHEN ? THEN 0 ELSE 1 END,
          composite_score DESC
    """, [asset] + wallet_addresses + [asset]).fetchall()
    conn.close()

    # Build score lookup — prefer asset-specific score over ALL
    score_map: dict[str, dict] = {}
    for row in score_rows:
        w = row["wallet"]
        if w not in score_map:
            score_map[w] = {"score": row["composite_score"], "tier": row["tier"]}

    # Threshold: if filters enabled use MIN_COMPOSITE_SCORE, else 0 (all qualify)
    threshold = cfg.MIN_COMPOSITE_SCORE if cfg.QUALITY_FILTERS_ENABLED else 0.0

    # Segregate qualified holders by side
    up_total = down_total = 0
    up_qualified_shares = down_qualified_shares = 0
    qualified_up   = []
    qualified_down = []

    for h in holders:
        if h["side"] == "UP":
            up_total += h["shares"]
        else:
            down_total += h["shares"]

        s = score_map.get(h["wallet"])
        score = s["score"] if s else 0.0
        tier  = s["tier"] if s else 3

        h["composite_score"] = score
        h["tier"]            = tier
        h["qualifies"]       = score >= threshold

        if h["qualifies"]:
            if h["side"] == "UP":
                qualified_up.append(h)
                up_qualified_shares += h["shares"]
            else:
                qualified_down.append(h)
                down_qualified_shares += h["shares"]

    up_pct   = (up_qualified_shares / up_total)   if up_total   > 0 else 0
    down_pct = (down_qualified_shares / down_total) if down_total > 0 else 0

    # Determine consensus: which side has more qualified holders with enough concentration
    consensus = None
    if (len(qualified_up) >= cfg.MIN_QUALIFIED_HOLDERS and
            up_pct >= cfg.MIN_HOLDER_CONC):
        consensus = "UP"
    if (len(qualified_down) >= cfg.MIN_QUALIFIED_HOLDERS and
            down_pct >= cfg.MIN_HOLDER_CONC):
        # Both sides qualify — pick the one with higher concentration
        if consensus == "UP":
            consensus = "UP" if up_pct >= down_pct else "DOWN"
        else:
            consensus = "DOWN"

    result = {
        "all_holders":         holders,
        "qualified_up":        qualified_up,
        "qualified_down":      qualified_down,
        "up_share_total":      up_total,
        "down_share_total":    down_total,
        "up_qualified_pct":    round(up_pct, 4),
        "down_qualified_pct":  round(down_pct, 4),
        "consensus_side":      consensus,
        "fetched_at":          now,
    }

    _holder_cache[market_id] = result

    log.info(
        "[HolderScanner] %s | UP: %d holders (%.0f%% qualified) | "
        "DOWN: %d holders (%.0f%% qualified) | consensus=%s",
        market_id[:12],
        len([h for h in holders if h["side"]=="UP"]), up_pct*100,
        len([h for h in holders if h["side"]=="DOWN"]), down_pct*100,
        consensus or "NONE"
    )

    # Persist snapshot to DB
    try:
        conn2 = get_conn()
        for h in holders:
            conn2.execute("""
                INSERT INTO holder_snapshots
                    (market_id, wallet, side, shares, size_usd, fetched_at)
                VALUES (?,?,?,?,?,?)
            """, (market_id, h["wallet"], h["side"],
                  h["shares"], h["size_usd"], int(now)))
        conn2.commit()
        conn2.close()
    except Exception as e:
        log.debug("[HolderScanner] DB write failed: %s", e)

    return result
