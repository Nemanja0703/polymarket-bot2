"""
paper_trader/paper_trader.py — Main loop.

Runs 5 accounts simultaneously, one per TF variant (5/10/15/30/60-min candles).
Each account independently runs the full gate pipeline.

Architecture:
  - Outer loop: per 5-min market window
  - Pre-compute phase: runs BETWEEN markets (candles + holder pre-fetch)
  - Decision phase: run pipeline for each account as fast as possible
  - Settlement phase: resolve pending paper trades when market closes

Staleness is enforced at every data access point.
Old information = no action, logged as STALE_ABORT.
"""
import time
import logging
import argparse
from datetime import datetime, timezone

from shared.db       import get_conn, init_db
from shared.risk_engine import init_account, is_tradeable, record_trade_result
import shared.config as cfg
from data.market_watcher import get_market, fetch_live_markets
from data.binance        import get_candles
from data.holder_scanner import get_qualified_holders
from intelligence.gate_engine import run_pipeline

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)

# Account ID format: TF{minutes}_{asset}
def account_id(tf: int, asset: str) -> str:
    return f"TF{tf}_{asset}"


def setup_accounts():
    """Initialise all paper accounts on first run."""
    for tf in cfg.TF_VARIANTS:
        for asset in cfg.TARGET_ASSETS:
            init_account(account_id(tf, asset), tf, asset)


def precompute(asset: str):
    """
    Runs between markets. Pre-fetches candles and holder data
    so the decision phase starts with warm caches.
    This is the preparation window — results will be used in
    the next market's decision pipeline.
    """
    log.debug("[Precompute] Warming caches for %s", asset)
    try:
        for tf in cfg.TF_VARIANTS:
            get_candles(asset, tf, force_refresh=True)
        # Fetch live markets to warm market cache
        fetch_live_markets()
    except Exception as e:
        log.debug("[Precompute] Cache warm failed: %s", e)


def simulate_fill(side: str, market: dict) -> float | None:
    """
    Paper trade fill simulation.
    Returns fill price (outcome price for the chosen side) or None if unavailable.
    """
    if side == "UP":
        price = market.get("outcome_up_price")
    else:
        price = market.get("outcome_down_price")

    if price is None:
        # Fallback: assume 0.50 (even market)
        price = 0.50

    return float(price)


def settle_pending_trades(conn, market_id: str, asset: str):
    """
    When a market resolves, determine WIN/LOSS for all open paper trades.
    In paper mode we check final price: outcome_price -> 1.0 means WIN, -> 0.0 means LOSS.
    """
    now = int(time.time())

    # Fetch final market state
    try:
        import requests
        r = requests.get(
            "https://gamma-api.polymarket.com/markets",
            params={"conditionId": market_id, "limit": 1},
            timeout=8
        )
        items = r.json() if isinstance(r.json(), list) else r.json().get("data", [])
        if not items:
            return
        m = items[0]
        outcomes = m.get("outcomes", [])
        prices   = [float(p) for p in m.get("outcomePrices", [])]

        winner = None
        if prices:
            max_p = max(prices)
            if max_p >= 0.95:   # clear winner
                idx = prices.index(max_p)
                if idx < len(outcomes):
                    o = str(outcomes[idx]).upper()
                    winner = "UP" if "UP" in o else ("DOWN" if "DOWN" in o else None)
    except Exception as e:
        log.debug("[Settle] Could not fetch outcome for %s: %s", market_id[:12], e)
        return

    if winner is None:
        return

    # Get all open paper trades for this market
    open_trades = conn.execute("""
        SELECT id, account_id, side, size_usd, entry_price
        FROM paper_trades
        WHERE market_id=? AND outcome='OPEN'
    """, (market_id,)).fetchall()

    for t in open_trades:
        won      = (t["side"] == winner)
        # Binary market: WIN → ~2x (depends on entry price), LOSS → 0
        # Simplified: entry at price P, win returns 1.0/P * size_usd, lose returns 0
        entry_p  = t["entry_price"] or 0.50
        if won:
            pnl      = t["size_usd"] * (1.0 / entry_p - 1)   # gross profit minus stake
            exit_p   = 1.0
            outcome  = "WIN"
        else:
            pnl      = -t["size_usd"]
            exit_p   = 0.0
            outcome  = "LOSS"

        conn.execute("""
            UPDATE paper_trades
            SET outcome=?, exit_price=?, pnl=?, closed_at=?
            WHERE id=?
        """, (outcome, exit_p, round(pnl, 4), now, t["id"]))

        record_trade_result(t["account_id"], won, pnl)
        log.info("[Settle] %s | %s %s → %s pnl=%.2f",
                 t["account_id"], t["side"], market_id[:12], outcome, pnl)

    conn.commit()


def run_decision_cycle(asset: str, market: dict, conn):
    """
    Run the gate pipeline for all TF variants for one asset.
    Place paper trades for any that pass.
    """
    for tf in cfg.TF_VARIANTS:
        acc_id = account_id(tf, asset)

        # Risk check
        tradeable, risk_reason = is_tradeable(acc_id)
        if not tradeable:
            log.debug("[%s] Skipping — %s", acc_id, risk_reason)
            _log_pipeline(conn, market["market_id"], asset, "RISK_BLOCK", "SKIP", risk_reason, 0)
            continue

        # Run full pipeline
        result = run_pipeline(asset, tf)

        # Log to DB
        _log_pipeline(
            conn, market["market_id"], asset,
            result.get("stage", "UNKNOWN"),
            result["decision"],
            result["reason"],
            result.get("elapsed_ms", 0)
        )

        if result["decision"] != "EXECUTE":
            log.info("[%s] SKIP | %s", acc_id, result["reason"])
            continue

        # Determine position size
        state = conn.execute(
            "SELECT balance FROM account_state WHERE account_id=?", (acc_id,)
        ).fetchone()
        balance   = state["balance"] if state else cfg.PAPER_BALANCE
        size_usd  = cfg.get_position_size(balance, tier=result["tier"])

        # Simulate fill
        fill_price = simulate_fill(result["side"], market)
        if not fill_price:
            log.warning("[%s] No fill price available", acc_id)
            continue

        now = int(time.time())
        conn.execute("""
            INSERT INTO paper_trades
                (account_id, market_id, asset, side, size_usd,
                 entry_price, outcome, opened_at)
            VALUES (?,?,?,?,?,?,?,?)
        """, (acc_id, market["market_id"], asset, result["side"],
              size_usd, fill_price, "OPEN", now))
        conn.commit()

        log.info(
            "[%s] PAPER TRADE | %s %s $%.2f @ %.3f | confidence=%d tier=%d",
            acc_id, result["side"], asset, size_usd,
            fill_price, result["confidence"], result["tier"]
        )


def _log_pipeline(conn, market_id, asset, stage, result_str, reason, elapsed_ms):
    try:
        conn.execute("""
            INSERT INTO pipeline_log (ts, market_id, asset, stage, result, reason, elapsed_ms)
            VALUES (?,?,?,?,?,?,?)
        """, (int(time.time()), market_id, asset, stage, result_str, reason, elapsed_ms))
        conn.commit()
    except Exception:
        pass


def print_status(conn):
    """Print a quick summary of all accounts."""
    print("\n" + "─" * 65)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"  PAPER TRADING STATUS — {ts}")
    print("─" * 65)

    rows = conn.execute("""
        SELECT account_id, tf_minutes, asset, balance, peak_balance,
               consecutive_losses, status
        FROM account_state
        ORDER BY tf_minutes, asset
    """).fetchall()

    for r in rows:
        trades = conn.execute(
            "SELECT COUNT(*) FROM paper_trades WHERE account_id=? AND outcome!='OPEN'",
            (r["account_id"],)
        ).fetchone()[0]
        wins = conn.execute(
            "SELECT COUNT(*) FROM paper_trades WHERE account_id=? AND outcome='WIN'",
            (r["account_id"],)
        ).fetchone()[0]
        pnl  = conn.execute(
            "SELECT COALESCE(SUM(pnl),0) FROM paper_trades WHERE account_id=?",
            (r["account_id"],)
        ).fetchone()[0]
        wr   = (wins / trades * 100) if trades else 0

        drawdown = ((r["peak_balance"] - r["balance"]) / r["peak_balance"] * 100
                    if r["peak_balance"] > 0 else 0)

        print(
            f"  {r['account_id']:<14} TF={r['tf_minutes']:2d}m {r['asset']:<4} | "
            f"bal=${r['balance']:.2f} dd={drawdown:.1f}% | "
            f"{trades} trades wr={wr:.0f}% pnl=${pnl:.2f} | {r['status']}"
        )
    print("─" * 65 + "\n")


def main(max_cycles: int | None = None):
    init_db()
    setup_accounts()
    conn = get_conn()

    n_assets = len(cfg.TARGET_ASSETS)
    n_tfs    = len(cfg.TF_VARIANTS)
    log.info("=" * 65)
    log.info("  PAPER TRADER STARTED")
    log.info("  Assets: %s | TF variants: %s", cfg.TARGET_ASSETS, cfg.TF_VARIANTS)
    log.info("  Accounts: %d  |  Quality filters: %s",
             n_assets * n_tfs,
             "ON" if cfg.QUALITY_FILTERS_ENABLED else "OFF")
    log.info("  Mode: %s", cfg.MODE)
    log.info("=" * 65)

    cycle        = 0
    last_status  = 0
    open_markets: dict[str, dict] = {}  # asset → market when entered

    try:
        while True:
            cycle += 1
            cycle_start = time.time()
            log.info("[Cycle #%d]  %s", cycle,
                     datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))

            # ── Pre-compute: warm caches ──────────────────────────
            for asset in cfg.TARGET_ASSETS:
                precompute(asset)

            # ── Run decisions for each asset ──────────────────────
            for asset in cfg.TARGET_ASSETS:
                market = get_market(asset)
                if not market:
                    log.info("[%s] No live market this cycle", asset)
                    continue

                mid = market["market_id"]

                # If this is a new market (different from last cycle), settle old one
                prev = open_markets.get(asset)
                if prev and prev["market_id"] != mid:
                    log.info("[%s] Market changed — settling %s", asset, prev["market_id"][:12])
                    settle_pending_trades(conn, prev["market_id"], asset)

                open_markets[asset] = market

                # Only enter if enough time left (compute live, not from stale cache)
                seconds_left = market["end_time"] - time.time()
                if seconds_left < cfg.MIN_SECS_BEFORE_RESOL:
                    log.info("[%s] %.0fs left — too close, skipping decision",
                             asset, seconds_left)
                    continue

                run_decision_cycle(asset, market, conn)

            # ── Status print every 10 cycles ─────────────────────
            if time.time() - last_status > 600:  # every 10 min
                print_status(conn)
                last_status = time.time()

            # ── Break if max_cycles set (for testing) ─────────────
            if max_cycles and cycle >= max_cycles:
                break

            # ── Sleep: 5-min markets — poll every 30 seconds ─────
            elapsed = time.time() - cycle_start
            sleep_t = max(0, 30 - elapsed)
            log.info("[Cycle #%d] Done in %.1fs | sleeping %.0fs",
                     cycle, elapsed, sleep_t)
            time.sleep(sleep_t)

    except KeyboardInterrupt:
        log.info("\nStopped by user.")
        print_status(conn)

    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=None,
                        help="Max cycles (for testing)")
    args = parser.parse_args()
    main(max_cycles=args.cycles)
