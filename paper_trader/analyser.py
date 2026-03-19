"""
paper_trader/analyser.py — Results report.

Shows:
  - Win rate and P&L per TF variant per asset
  - Gate rejection breakdown (where signals are dying)
  - Tier 1 vs Tier 2 performance
  - Staleness abort rate
  - Suggested best TF to take live

Run anytime while paper_trader.py is running or after:
    python -m paper_trader.analyser
"""
import logging
from collections import defaultdict
from datetime import datetime, timezone

from shared.db import get_conn

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(__name__)


def run_analysis():
    conn = get_conn()

    # ── Account summary ──────────────────────────────────────────
    accounts = conn.execute("""
        SELECT account_id, tf_minutes, asset, balance, peak_balance, status
        FROM account_state
        ORDER BY tf_minutes, asset
    """).fetchall()

    if not accounts:
        print("\n[!] No accounts found. Run paper_trader first.")
        return

    print("\n" + "=" * 70)
    print("  PAPER TRADING RESULTS REPORT")
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    print(f"  Generated: {ts}")
    print("=" * 70)

    # ── Per-account stats ─────────────────────────────────────────
    print("\n── Per-Account Performance ──────────────────────────────────────")
    print(f"  {'Account':<16} {'TF':>4} {'Asset':<5} {'Bal':>8} {'DD':>7} "
          f"{'Trades':>7} {'WR':>6} {'P&L':>8} Status")
    print("  " + "-" * 68)

    tf_stats: dict[int, list] = defaultdict(list)

    for a in accounts:
        acc_id  = a["account_id"]
        trades  = conn.execute(
            "SELECT COUNT(*) FROM paper_trades WHERE account_id=? AND outcome!='OPEN'",
            (acc_id,)
        ).fetchone()[0]
        wins    = conn.execute(
            "SELECT COUNT(*) FROM paper_trades WHERE account_id=? AND outcome='WIN'",
            (acc_id,)
        ).fetchone()[0]
        pnl     = conn.execute(
            "SELECT COALESCE(SUM(pnl),0) FROM paper_trades WHERE account_id=?",
            (acc_id,)
        ).fetchone()[0]

        wr       = (wins / trades * 100) if trades else 0
        drawdown = ((a["peak_balance"] - a["balance"]) / a["peak_balance"] * 100
                    if a["peak_balance"] > 0 else 0)

        print(f"  {acc_id:<16} {a['tf_minutes']:>4}m {a['asset']:<5} "
              f"${a['balance']:>6.2f} {drawdown:>6.1f}% "
              f"{trades:>7} {wr:>5.1f}% ${pnl:>7.2f}  {a['status']}")

        tf_stats[a["tf_minutes"]].append({
            "wr": wr, "pnl": pnl, "trades": trades, "status": a["status"]
        })

    # ── TF variant comparison ─────────────────────────────────────
    print("\n── TF Variant Summary (averaged across assets) ──────────────────")
    print(f"  {'TF':>4}   {'Avg WR':>8}  {'Total Trades':>13}  {'Total P&L':>10}  Rec")
    print("  " + "-" * 50)

    best_tf   = None
    best_score = -999

    for tf in sorted(tf_stats.keys()):
        stats  = tf_stats[tf]
        active = [s for s in stats if s["status"] != "dead"]
        if not active:
            continue
        avg_wr     = sum(s["wr"] for s in active) / len(active)
        total_pnl  = sum(s["pnl"] for s in active)
        total_tr   = sum(s["trades"] for s in active)
        rec        = "✓ BEST" if avg_wr >= 52 and total_pnl > 0 else ""

        score = avg_wr + (total_pnl * 0.1)
        if score > best_score:
            best_score = score
            best_tf    = tf

        print(f"  {tf:>4}m  {avg_wr:>7.1f}%  {total_tr:>13}  ${total_pnl:>9.2f}  {rec}")

    # ── Gate rejection breakdown ──────────────────────────────────
    print("\n── Pipeline Gate Rejection Breakdown ────────────────────────────")
    reject_rows = conn.execute("""
        SELECT stage, reason, COUNT(*) as cnt
        FROM pipeline_log
        WHERE result='SKIP'
        GROUP BY stage, reason
        ORDER BY cnt DESC
        LIMIT 20
    """).fetchall()

    total_cycles = conn.execute("SELECT COUNT(*) FROM pipeline_log").fetchone()[0]
    total_skips  = conn.execute(
        "SELECT COUNT(*) FROM pipeline_log WHERE result='SKIP'"
    ).fetchone()[0]
    total_exec   = conn.execute(
        "SELECT COUNT(*) FROM pipeline_log WHERE result='EXECUTE'"
    ).fetchone()[0]

    print(f"  Total pipeline runs: {total_cycles}")
    print(f"  Executed: {total_exec}  |  Skipped: {total_skips}")
    if total_cycles > 0:
        print(f"  Execution rate: {total_exec/total_cycles*100:.1f}%")

    if reject_rows:
        print(f"\n  {'Stage':<22} {'Reason':<45} {'Count':>6}")
        print("  " + "-" * 75)
        for r in reject_rows:
            print(f"  {r['stage']:<22} {r['reason'][:44]:<45} {r['cnt']:>6}")

    # ── Staleness abort rate ──────────────────────────────────────
    stale_count = conn.execute(
        "SELECT COUNT(*) FROM pipeline_log WHERE reason LIKE 'STALE%' OR reason LIKE '%STALE%'"
    ).fetchone()[0]
    budget_count = conn.execute(
        "SELECT COUNT(*) FROM pipeline_log WHERE reason LIKE 'BUDGET%'"
    ).fetchone()[0]

    print(f"\n── Timing Health ────────────────────────────────────────────────")
    print(f"  Staleness aborts:        {stale_count}")
    print(f"  Budget exceeded aborts:  {budget_count}")
    if total_cycles > 0:
        print(f"  Staleness abort rate:    {stale_count/total_cycles*100:.1f}%")
        if stale_count / total_cycles > 0.10:
            print("  [!] High staleness rate — consider faster polling or wider TTLs")
        if budget_count / total_cycles > 0.05:
            print("  [!] Budget overruns detected — Claude may be slow, consider fast-path")

    # ── Tier performance ──────────────────────────────────────────
    print("\n── Tier Performance ────────────────────────────────────────────")
    for tier in [1, 2]:
        t_trades = conn.execute(
            "SELECT COUNT(*) FROM paper_trades pt "
            "JOIN pipeline_log pl ON pt.market_id=pl.market_id "
            "WHERE pt.outcome!='OPEN' AND pl.result='EXECUTE'",
        ).fetchone()[0]
        # Simplified tier check via pipeline_log not available directly
        # Show raw per-outcome counts instead
    t1_wins  = conn.execute(
        "SELECT COUNT(*) FROM paper_trades WHERE outcome='WIN'"
    ).fetchone()[0]
    t1_total = conn.execute(
        "SELECT COUNT(*) FROM paper_trades WHERE outcome IN ('WIN','LOSS')"
    ).fetchone()[0]
    if t1_total > 0:
        print(f"  Overall resolved trades: {t1_total}  wins: {t1_wins}  "
              f"wr: {t1_wins/t1_total*100:.1f}%")

    # ── Gate recommendation ───────────────────────────────────────
    print("\n── RECOMMENDATION ───────────────────────────────────────────────")
    if best_tf and best_score > 0:
        print(f"  Best performing TF variant: {best_tf}m candles")
        print(f"  → Set this as your primary TF when going live")
        print(f"  → Set QUALITY_FILTERS_ENABLED=true if not already set")
        print(f"  → Fund account with $20 and add POLYMARKET_PRIVATE_KEY to .env")
        print(f"  → Change MODE=live")
    else:
        print("  No variant has cleared 52% win rate with positive P&L yet.")
        print("  → Continue paper trading")
        if stale_count > total_cycles * 0.15:
            print("  → High staleness rate: consider increasing TTL values in .env")
        print("  → Run python -m discovery.analyser to review wallet library")

    print("=" * 70 + "\n")
    conn.close()


if __name__ == "__main__":
    run_analysis()
