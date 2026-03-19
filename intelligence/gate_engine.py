"""
intelligence/gate_engine.py — The 5-gate decision pipeline.

Gates run sequentially. Any failure aborts immediately — no partial decisions.
Every data access is checked for staleness via PipelineGuard.

Gate 1 — Qualified holder alignment (min N wallets on same side)
Gate 2 — Position concentration (qualified wallets hold >= X% of side shares)
Gate 3 — Momentum confirmation (Binance candle direction must not oppose trade)
Gate 4 — Time filter (>= MIN_SECS_BEFORE_RESOL remaining)
Gate 5 — Claude independent analysis (confidence >= threshold)

Returns:
    { "decision": "EXECUTE" | "SKIP", "side": "UP"/"DOWN", "reason": str,
      "confidence": int, "tier": int, "pipeline": {...} }
"""
import time
import logging

from shared.staleness import (
    PipelineGuard, StaleDataError, BudgetExceededError, ResolutionTooCloseError
)
from shared.db import get_conn
import shared.config as cfg
from data.market_watcher  import get_market
from data.holder_scanner  import get_qualified_holders
from data.binance         import get_momentum

log = logging.getLogger(__name__)

# Lazy import to avoid circular
def _claude_gate(market: dict, holders: dict, momentum: dict, side: str) -> dict:
    from intelligence.claude_gate import evaluate
    return evaluate(market, holders, momentum, side)


def run_pipeline(asset: str, tf_minutes: int) -> dict:
    """
    Full 5-gate pipeline for one asset on one timeframe variant.

    Returns decision dict. Never raises — all exceptions are caught and
    returned as SKIP with reason.
    """
    guard = PipelineGuard(budget_seconds=cfg.PIPELINE_BUDGET)
    now   = time.time()

    def _abort(reason: str, stage: str = "UNKNOWN") -> dict:
        return {
            "decision":  "SKIP",
            "side":      None,
            "reason":    reason,
            "stage":     stage,
            "confidence": 0,
            "tier":       0,
            "elapsed_ms": int(guard.elapsed() * 1000),
            "pipeline":  guard.summary(),
        }

    # ── Fetch market ─────────────────────────────────────────────
    try:
        market = get_market(asset)
    except Exception as e:
        return _abort(f"MARKET_FETCH_ERROR: {e}", "MARKET_FETCH")

    if not market:
        return _abort("NO_LIVE_MARKET", "MARKET_FETCH")

    # ── Staleness: market data ────────────────────────────────────
    try:
        guard.check_data_freshness("MARKET_DATA", market["fetched_at"], cfg.MARKET_DATA_TTL)
    except StaleDataError as e:
        return _abort(str(e), "MARKET_STALE")

    # ── Gate 4 (time) — check early, cheapest gate ────────────────
    try:
        guard.check_resolution_window(market["end_time"], cfg.MIN_SECS_BEFORE_RESOL)
    except ResolutionTooCloseError as e:
        return _abort(str(e), "GATE4_TIME")

    # ── Fetch holders ─────────────────────────────────────────────
    try:
        holders = get_qualified_holders(market["market_id"], asset)
    except Exception as e:
        return _abort(f"HOLDER_FETCH_ERROR: {e}", "HOLDER_FETCH")

    if not holders:
        return _abort("NO_HOLDER_DATA", "HOLDER_FETCH")

    # ── Staleness: holder data ─────────────────────────────────────
    try:
        guard.check_data_freshness("HOLDER_DATA", holders["fetched_at"], cfg.HOLDER_DATA_TTL)
    except StaleDataError as e:
        return _abort(str(e), "HOLDER_STALE")

    # ── Gate 1 — Qualified holder alignment ──────────────────────
    side = holders["consensus_side"]
    if not side:
        log.info("[Gate1] FAIL — no consensus side | asset=%s", asset)
        return _abort("GATE1_NO_CONSENSUS", "GATE1")

    # Count qualified holders on consensus side
    qualified = holders["qualified_up"] if side == "UP" else holders["qualified_down"]
    if len(qualified) < cfg.MIN_QUALIFIED_HOLDERS:
        log.info("[Gate1] FAIL — only %d qualified holders (need %d) | asset=%s side=%s",
                 len(qualified), cfg.MIN_QUALIFIED_HOLDERS, asset, side)
        return _abort(
            f"GATE1_INSUFFICIENT_QUALIFIED: {len(qualified)}/{cfg.MIN_QUALIFIED_HOLDERS}",
            "GATE1"
        )
    log.info("[Gate1] PASS | %d qualified holders on %s | asset=%s",
             len(qualified), side, asset)

    # ── Gate 2 — Position concentration ──────────────────────────
    conc = holders["up_qualified_pct"] if side == "UP" else holders["down_qualified_pct"]
    if conc < cfg.MIN_HOLDER_CONC:
        log.info("[Gate2] FAIL — concentration %.1f%% < %.1f%% | asset=%s side=%s",
                 conc*100, cfg.MIN_HOLDER_CONC*100, asset, side)
        return _abort(
            f"GATE2_LOW_CONCENTRATION: {conc:.2%} < {cfg.MIN_HOLDER_CONC:.2%}",
            "GATE2"
        )
    log.info("[Gate2] PASS | concentration=%.1f%% | asset=%s side=%s",
             conc*100, asset, side)

    # ── Fetch momentum ────────────────────────────────────────────
    try:
        momentum = get_momentum(asset, tf_minutes)
    except Exception as e:
        return _abort(f"MOMENTUM_FETCH_ERROR: {e}", "MOMENTUM_FETCH")

    if not momentum:
        return _abort("NO_MOMENTUM_DATA", "MOMENTUM_FETCH")

    # ── Staleness: candle data ─────────────────────────────────────
    try:
        guard.check_data_freshness("CANDLE_DATA", momentum["fetched_at"], cfg.CANDLE_TTL)
    except StaleDataError as e:
        return _abort(str(e), "CANDLE_STALE")

    # ── Gate 3 — Momentum alignment ──────────────────────────────
    mdir = momentum["direction"]
    if mdir != "FLAT" and mdir != side:
        log.info("[Gate3] FAIL — momentum=%s opposes trade side=%s | asset=%s tf=%sm",
                 mdir, side, asset, tf_minutes)
        return _abort(
            f"GATE3_MOMENTUM_OPPOSING: candle={mdir} trade={side}",
            "GATE3"
        )
    log.info("[Gate3] PASS | momentum=%s side=%s | asset=%s tf=%sm",
             mdir, side, asset, tf_minutes)

    # ── Budget check before expensive Claude call ────────────────
    try:
        guard.check_budget()
    except BudgetExceededError as e:
        return _abort(str(e), "BUDGET_PRE_CLAUDE")

    # ── Gate 5 — Claude independent analysis ─────────────────────
    try:
        claude_result = _claude_gate(market, holders, momentum, side)
    except Exception as e:
        return _abort(f"CLAUDE_GATE_ERROR: {e}", "GATE5")

    # ── Staleness: Claude evaluation ──────────────────────────────
    try:
        guard.check_data_freshness("CLAUDE_EVAL", claude_result["evaluated_at"],
                                   cfg.CLAUDE_EVAL_TTL)
    except StaleDataError as e:
        return _abort(str(e), "CLAUDE_STALE")

    if claude_result["confidence"] < cfg.CLAUDE_MIN_CONF:
        log.info("[Gate5] FAIL — Claude confidence=%d < %d | asset=%s side=%s",
                 claude_result["confidence"], cfg.CLAUDE_MIN_CONF, asset, side)
        return _abort(
            f"GATE5_LOW_CONFIDENCE: {claude_result['confidence']}/{cfg.CLAUDE_MIN_CONF}",
            "GATE5"
        )

    if claude_result.get("direction") and claude_result["direction"] != side:
        log.info("[Gate5] FAIL — Claude direction=%s opposes consensus=%s",
                 claude_result["direction"], side)
        return _abort(
            f"GATE5_CLAUDE_DISAGREES: claude={claude_result['direction']} consensus={side}",
            "GATE5"
        )

    log.info("[Gate5] PASS | confidence=%d | asset=%s side=%s",
             claude_result["confidence"], asset, side)

    # ── Final budget check ────────────────────────────────────────
    try:
        guard.check_budget()
    except BudgetExceededError as e:
        return _abort(str(e), "BUDGET_FINAL")

    # ── Determine tier for sizing ──────────────────────────────────
    top_tier = min((h["tier"] for h in qualified if h.get("tier") in (1, 2)),
                   default=3)

    log.info(
        "[Pipeline] EXECUTE | asset=%s side=%s tier=%d confidence=%d elapsed=%.1fs",
        asset, side, top_tier, claude_result["confidence"], guard.elapsed()
    )

    return {
        "decision":    "EXECUTE",
        "side":        side,
        "reason":      "ALL_GATES_PASSED",
        "stage":       "EXECUTE",
        "confidence":  claude_result["confidence"],
        "tier":        top_tier,
        "elapsed_ms":  int(guard.elapsed() * 1000),
        "market":      market,
        "momentum":    momentum,
        "claude":      claude_result,
        "pipeline":    guard.summary(),
    }
