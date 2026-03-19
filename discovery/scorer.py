"""
discovery/scorer.py — Phase 3: Score and tier wallets.

Reads raw_trades, computes 6-factor composite score per wallet per asset,
writes results to wallet_scores and active_library.

Run AFTER setting thresholds and QUALITY_FILTERS_ENABLED=true:
    python -m discovery.scorer

If QUALITY_FILTERS_ENABLED=false, scores all wallets without filtering
(useful for seeing the full score distribution).
"""
import math
import time
import logging
from collections import defaultdict

from shared.db import get_conn, init_db
import shared.config as cfg

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)


# ── 6-factor helpers ─────────────────────────────────────────────

def _win_rate(trades: list[dict]) -> float:
    resolved = [t for t in trades if t["outcome"] in ("WIN", "LOSS")]
    if not resolved:
        return 0.0
    return sum(1 for t in resolved if t["outcome"] == "WIN") / len(resolved)


def _consistency_index(trades: list[dict], window=20) -> float:
    """Rolling std-dev of win rate. Lower is better (more consistent)."""
    resolved = [t for t in sorted(trades, key=lambda x: x.get("entered_at") or 0)
                if t["outcome"] in ("WIN", "LOSS")]
    if len(resolved) < window:
        return 0.0
    seq    = [1 if t["outcome"] == "WIN" else 0 for t in resolved]
    rates  = [sum(seq[i:i+window]) / window for i in range(len(seq) - window + 1)]
    mean   = sum(rates) / len(rates)
    var    = sum((r - mean)**2 for r in rates) / len(rates)
    return math.sqrt(var)


def _cold_streak(trades: list[dict]) -> int:
    resolved = sorted([t for t in trades if t["outcome"] in ("WIN", "LOSS")],
                      key=lambda x: x.get("entered_at") or 0)
    max_s = current = 0
    for t in resolved:
        if t["outcome"] == "LOSS":
            current += 1
            max_s = max(max_s, current)
        else:
            current = 0
    return max_s


def _recency_alignment(trades: list[dict]) -> float:
    """last-30-trade win rate minus all-time win rate."""
    resolved = sorted([t for t in trades if t["outcome"] in ("WIN", "LOSS")],
                      key=lambda x: x.get("entered_at") or 0)
    if len(resolved) < 5:
        return 0.0
    all_wr    = sum(1 for t in resolved if t["outcome"] == "WIN") / len(resolved)
    last30    = resolved[-30:]
    last30_wr = sum(1 for t in last30 if t["outcome"] == "WIN") / len(last30)
    return last30_wr - all_wr


def _size_conviction(trades: list[dict]) -> float:
    resolved = [t for t in trades if t["outcome"] in ("WIN", "LOSS")]
    if not resolved:
        return 0.0
    total_usd   = sum(t["size_usd"] for t in resolved) or 1
    weighted_wr = sum(t["size_usd"] for t in resolved if t["outcome"] == "WIN") / total_usd
    unweighted  = sum(1 for t in resolved if t["outcome"] == "WIN") / len(resolved)
    return weighted_wr - unweighted


def _composite_score(wr, consistency, recency, asset_wr, size_conv, cold_s,
                     max_cold_allowed=10) -> float:
    """
    Weighted composite score 0.0–1.0.
    consistency and cold_streak are inverted (lower raw value = higher contribution).
    """
    # Normalize consistency: 0 = perfect, scale so 0.0 std-dev → 1.0, 0.3 → 0.0
    consistency_score = max(0.0, 1.0 - (consistency / 0.3))

    # Normalize cold streak: 0 losses → 1.0, max_cold_allowed → 0.0
    cold_score = max(0.0, 1.0 - (cold_s / max_cold_allowed))

    # Recency alignment: clamp to [-0.2, +0.2], scale to [0, 1]
    recency_score = (max(-0.2, min(0.2, recency)) + 0.2) / 0.4

    # Size conviction: clamp to [-0.3, +0.3], scale to [0, 1]
    conviction_score = (max(-0.3, min(0.3, size_conv)) + 0.3) / 0.6

    score = (
        wr                 * 0.30 +
        consistency_score  * 0.20 +
        recency_score      * 0.15 +
        asset_wr           * 0.20 +
        conviction_score   * 0.10 +
        cold_score         * 0.05
    )
    return round(min(1.0, max(0.0, score)), 4)


def _tier(score: float) -> int:
    if score >= cfg.TIER1_MIN_SCORE:
        return 1
    if score >= cfg.TIER2_MIN_SCORE:
        return 2
    return 3


def run_scorer():
    init_db()
    conn = get_conn()

    log.info("=" * 60)
    log.info("  SCORING PHASE")
    log.info("  Filters: %s", "ON" if cfg.QUALITY_FILTERS_ENABLED else "OFF (scoring all)")
    log.info("=" * 60)

    # Clear previous scores so stale data from filter-OFF runs doesn't persist
    conn.execute("DELETE FROM wallet_scores")
    conn.execute("DELETE FROM active_library")
    conn.commit()
    log.info("  Cleared previous scores.")

    # Load all resolved trades
    rows = conn.execute("""
        SELECT wallet, asset, side, size_usd, outcome, entered_at
        FROM raw_trades
        WHERE outcome IN ('WIN','LOSS')
        ORDER BY wallet, entered_at
    """).fetchall()
    rows = [dict(r) for r in rows]

    if not rows:
        log.warning("No resolved trades found. Run the crawler first.")
        return

    # Group by wallet
    by_wallet: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_wallet[r["wallet"]].append(r)

    # Group by (wallet, asset)
    by_wa: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        by_wa[(r["wallet"], r["asset"])].append(r)

    now_ts    = int(time.time())
    scored    = 0
    in_lib    = 0
    t1 = t2 = t3 = 0

    for wallet, all_trades in by_wallet.items():
        n_resolved = len([t for t in all_trades if t["outcome"] in ("WIN","LOSS")])

        # Apply minimum trades filter if filters are enabled
        if cfg.QUALITY_FILTERS_ENABLED and n_resolved < cfg.MIN_TRADES:
            continue

        # Score overall + per-asset
        for asset in ["ALL", "BTC", "ETH", "SOL"]:
            if asset == "ALL":
                trades = all_trades
            else:
                trades = by_wa.get((wallet, asset), [])
                if not trades:
                    continue

            n = len([t for t in trades if t["outcome"] in ("WIN","LOSS")])
            if n < 3:
                continue  # not enough data for this asset

            # Per-asset minimum trades filter
            if cfg.QUALITY_FILTERS_ENABLED and asset != "ALL" and n < cfg.MIN_TRADES:
                continue  # skip per-asset slices with too few trades

            wr          = _win_rate(trades)
            consistency = _consistency_index(trades)
            cold_s      = _cold_streak(trades)
            recency     = _recency_alignment(trades)
            asset_wr    = _win_rate(trades)   # same as wr for asset-specific slice
            size_conv   = _size_conviction(trades)

            composite   = _composite_score(wr, consistency, recency, asset_wr,
                                           size_conv, cold_s)
            tier        = _tier(composite)

            # Apply quality gate
            passes_filter = True
            if cfg.QUALITY_FILTERS_ENABLED:
                passes_filter = (
                    wr        >= cfg.MIN_WIN_RATE and
                    n_resolved >= cfg.MIN_TRADES and
                    consistency <= cfg.MIN_CONSISTENCY_INDEX and
                    cold_s     <= cfg.MAX_COLD_STREAK and
                    recency    >= cfg.MIN_RECENCY_ALIGNMENT and
                    asset_wr   >= cfg.MIN_ASSET_WIN_RATE and
                    composite  >= cfg.MIN_COMPOSITE_SCORE
                )
                if cfg.MIN_SIZE_CONVICTION > 0:
                    passes_filter = passes_filter and size_conv >= cfg.MIN_SIZE_CONVICTION

            # Upsert wallet_scores always
            conn.execute("""
                INSERT INTO wallet_scores
                    (wallet, asset, win_rate, total_resolved,
                     consistency_index, cold_streak, recency_alignment,
                     asset_win_rate, size_conviction, composite_score,
                     tier, scored_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(wallet, asset) DO UPDATE SET
                    win_rate=excluded.win_rate,
                    total_resolved=excluded.total_resolved,
                    consistency_index=excluded.consistency_index,
                    cold_streak=excluded.cold_streak,
                    recency_alignment=excluded.recency_alignment,
                    asset_win_rate=excluded.asset_win_rate,
                    size_conviction=excluded.size_conviction,
                    composite_score=excluded.composite_score,
                    tier=excluded.tier,
                    scored_at=excluded.scored_at
            """, (wallet, asset, wr, n, consistency, cold_s, recency,
                  asset_wr, size_conv, composite, tier, now_ts))

            scored += 1

            # Update active library if passes filter
            if passes_filter and tier in (1, 2):
                conn.execute("""
                    INSERT INTO active_library (wallet, asset, tier, composite_score, updated_at)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(wallet, asset) DO UPDATE SET
                        tier=excluded.tier,
                        composite_score=excluded.composite_score,
                        updated_at=excluded.updated_at
                """, (wallet, asset, tier, composite, now_ts))
                in_lib += 1
                if tier == 1: t1 += 1
                elif tier == 2: t2 += 1
            elif not passes_filter:
                # Remove from library if they no longer qualify
                conn.execute(
                    "DELETE FROM active_library WHERE wallet=? AND asset=?",
                    (wallet, asset)
                )
                t3 += 1

        if scored % 100 == 0 and scored > 0:
            conn.commit()
            log.info("  ... scored %d wallet-asset pairs ...", scored)

    conn.commit()

    # Print summary
    lib_count = conn.execute("SELECT COUNT(*) FROM active_library").fetchone()[0]
    log.info("=" * 60)
    log.info("  SCORING COMPLETE")
    log.info("  Wallet-asset pairs scored: %d", scored)
    log.info("  In active library:         %d", lib_count)
    log.info("  Tier 1 (score>=%.2f):     %d", cfg.TIER1_MIN_SCORE, t1)
    log.info("  Tier 2 (score>=%.2f):     %d", cfg.TIER2_MIN_SCORE, t2)
    log.info("=" * 60)

    # Show top 20
    min_tr = cfg.MIN_TRADES if cfg.QUALITY_FILTERS_ENABLED else 3
    top = conn.execute("""
        SELECT wallet, asset, composite_score, win_rate, total_resolved, tier
        FROM wallet_scores
        WHERE asset != 'ALL'
          AND total_resolved >= ?
        ORDER BY composite_score DESC
        LIMIT 20
    """, (min_tr,)).fetchall()
    if top:
        log.info("\n  TOP 20 WALLET-ASSET PAIRS:")
        log.info("  %-16s %-5s %5s  %5s  %6s  %s",
                 "Wallet", "Asset", "Score", "WinR", "Trades", "Tier")
        for row in top:
            log.info("  %-16s %-5s %5.3f  %5.1f%% %6d   T%d",
                     row["wallet"][:14]+"...", row["asset"],
                     row["composite_score"], row["win_rate"]*100,
                     row["total_resolved"], row["tier"])

    log.info("\n  Next step (paper trading):")
    log.info("  python -m paper_trader.paper_trader")

    conn.close()


if __name__ == "__main__":
    run_scorer()
