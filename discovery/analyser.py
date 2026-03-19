"""
discovery/analyser.py — Phase 2: Distribution analysis.

After the broad crawl, this generates a report showing:
- Win rate distribution across all wallets
- Where natural clusters form
- What the top 10% look like
- Suggested threshold values based on actual data

This report is what you read BEFORE setting QUALITY_FILTERS_ENABLED=true.

Run:
    python -m discovery.analyser
"""
import math
import time
import logging
from collections import defaultdict

from shared.db import get_conn

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)


def compute_consistency(win_sequence: list[int], window=20) -> float:
    """
    Rolling win-rate std-dev over windows of `window` trades.
    Lower = more consistent.
    Returns 0.0 if not enough data.
    """
    if len(win_sequence) < window:
        return 0.0

    rates = []
    for i in range(len(win_sequence) - window + 1):
        chunk = win_sequence[i:i+window]
        rates.append(sum(chunk) / window)

    if len(rates) < 2:
        return 0.0

    mean   = sum(rates) / len(rates)
    var    = sum((r - mean)**2 for r in rates) / len(rates)
    return math.sqrt(var)


def compute_cold_streak(outcomes: list[str]) -> int:
    """Max consecutive losses in a sequence of 'WIN'/'LOSS' outcomes."""
    max_streak = current = 0
    for o in outcomes:
        if o == "LOSS":
            current += 1
            max_streak = max(max_streak, current)
        else:
            current = 0
    return max_streak


def compute_size_conviction(rows: list[dict]) -> float:
    """
    Returns weighted_win_rate - unweighted_win_rate.
    Positive = bigger bets are more accurate (conviction signal).
    Negative = bigger bets lose more (noise or tilt).
    """
    resolved = [r for r in rows if r["outcome"] in ("WIN", "LOSS")]
    if not resolved:
        return 0.0

    total_usd   = sum(r["size_usd"] for r in resolved) or 1
    weighted_wr = sum(
        r["size_usd"] for r in resolved if r["outcome"] == "WIN"
    ) / total_usd

    unweighted_wr = sum(1 for r in resolved if r["outcome"] == "WIN") / len(resolved)

    return round(weighted_wr - unweighted_wr, 4)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    sorted_v = sorted(values)
    idx = int(len(sorted_v) * p / 100)
    idx = min(idx, len(sorted_v) - 1)
    return sorted_v[idx]


def run_analysis():
    conn = get_conn()

    # Load all resolved trades
    rows = conn.execute("""
        SELECT wallet, asset, side, size_usd, outcome, entered_at, resolved_at
        FROM raw_trades
        WHERE outcome IN ('WIN', 'LOSS')
        ORDER BY wallet, entered_at
    """).fetchall()

    if not rows:
        print("\n[!] No resolved trades found. Run the crawler first.")
        print("    python -m discovery.crawler\n")
        return

    rows = [dict(r) for r in rows]

    # Group by wallet
    by_wallet: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_wallet[r["wallet"]].append(r)

    # Group by wallet+asset
    by_wallet_asset: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        by_wallet_asset[(r["wallet"], r["asset"])].append(r)

    total_wallets = len(by_wallet)
    print("\n" + "=" * 65)
    print("  DISCOVERY ANALYSIS REPORT")
    print(f"  {total_wallets} wallets | {len(rows)} resolved trades")
    print("=" * 65)

    # ── Overall win rate distribution ─────────────────────────────
    win_rates     = []
    trade_counts  = []
    streaks       = []
    consistencies = []
    convictions   = []

    for wallet, trades in by_wallet.items():
        n       = len(trades)
        wins    = sum(1 for t in trades if t["outcome"] == "WIN")
        wr      = wins / n if n else 0
        outcomes = [t["outcome"] for t in sorted(trades, key=lambda x: x.get("entered_at") or 0)]
        seq     = [1 if o == "WIN" else 0 for o in outcomes]

        win_rates.append(wr)
        trade_counts.append(n)
        streaks.append(compute_cold_streak(outcomes))
        consistencies.append(compute_consistency(seq))
        convictions.append(compute_size_conviction(trades))

    def pct_above(values, threshold):
        return sum(1 for v in values if v >= threshold) / len(values) * 100 if values else 0

    print("\n── Win Rate Distribution (all wallets) ─────────────────")
    for threshold in [0.50, 0.55, 0.60, 0.62, 0.65, 0.70, 0.75, 0.80]:
        count = sum(1 for wr in win_rates if wr >= threshold)
        print(f"  >= {threshold:.0%}  →  {count:4d} wallets  ({count/total_wallets*100:.1f}%)")

    print("\n── Trade Count Distribution ────────────────────────────")
    for threshold in [10, 20, 50, 100, 200]:
        count = sum(1 for n in trade_counts if n >= threshold)
        print(f"  >= {threshold:3d} trades  →  {count:4d} wallets  ({count/total_wallets*100:.1f}%)")

    print("\n── Top 10% Win Rate Wallets ─────────────────────────────")
    p90_wr = percentile(win_rates, 90)
    top10  = [(w, by_wallet[w]) for w in by_wallet
              if len(by_wallet[w]) >= 10 and
              sum(1 for t in by_wallet[w] if t["outcome"]=="WIN") / len(by_wallet[w]) >= p90_wr]
    print(f"  P90 win rate threshold: {p90_wr:.1%}")
    print(f"  Wallets in top 10% (min 10 trades): {len(top10)}")
    if top10:
        sample = sorted(top10, key=lambda x: -len(x[1]))[:5]
        for wallet, trades in sample:
            wins = sum(1 for t in trades if t["outcome"] == "WIN")
            wr   = wins / len(trades)
            print(f"    {wallet[:14]}...  wr={wr:.1%}  trades={len(trades)}")

    print("\n── Consistency (std-dev, lower=better) ─────────────────")
    non_zero = [c for c in consistencies if c > 0]
    if non_zero:
        print(f"  Median consistency index: {percentile(non_zero, 50):.3f}")
        print(f"  P25 (top 75%):            {percentile(non_zero, 25):.3f}")
        print(f"  P10 (top 10%):            {percentile(non_zero, 10):.3f}")

    print("\n── Cold Streak Distribution ────────────────────────────")
    for threshold in [3, 4, 5, 7, 10]:
        count = sum(1 for s in streaks if s <= threshold)
        print(f"  max streak <= {threshold}  →  {count:4d} wallets  ({count/total_wallets*100:.1f}%)")

    print("\n── Size Conviction ──────────────────────────────────────")
    pos_conviction = sum(1 for c in convictions if c > 0)
    print(f"  Wallets where bigger bets win more: {pos_conviction} ({pos_conviction/total_wallets*100:.1f}%)")

    # ── Per-asset breakdown ────────────────────────────────────────
    print("\n── Per-Asset Breakdown ──────────────────────────────────")
    for asset in ["BTC", "ETH", "SOL"]:
        asset_rows = [r for r in rows if r["asset"] == asset]
        if not asset_rows:
            continue
        asset_wallets = set(r["wallet"] for r in asset_rows)
        wins = sum(1 for r in asset_rows if r["outcome"] == "WIN")
        wr   = wins / len(asset_rows) if asset_rows else 0
        print(f"  {asset}: {len(asset_rows)} trades | {len(asset_wallets)} wallets | avg wr={wr:.1%}")

    # ── Suggested thresholds ──────────────────────────────────────
    print("\n── SUGGESTED .env THRESHOLDS ────────────────────────────")
    sugg_wr          = round(percentile(win_rates, 75), 2)
    sugg_min_trades  = 20 if total_wallets > 100 else 10
    sugg_consistency = round(percentile([c for c in consistencies if c > 0], 40), 3)
    sugg_streak      = int(percentile(streaks, 60))
    good_wallets     = sum(1 for wr in win_rates if wr >= sugg_wr)

    print(f"  MIN_WIN_RATE={sugg_wr}            # P75 of all wallets")
    print(f"  MIN_TRADES={sugg_min_trades}               # adjust based on data density")
    print(f"  MIN_CONSISTENCY_INDEX={sugg_consistency}   # P40 of consistency scores")
    print(f"  MAX_COLD_STREAK={sugg_streak}              # P60 of observed streaks")
    print(f"  # Wallets passing suggested filters: {good_wallets} ({good_wallets/total_wallets*100:.1f}%)")
    print()
    print("  Copy these into your .env, then set:")
    print("  QUALITY_FILTERS_ENABLED=true")
    print("  Then run: python -m discovery.scorer")
    print("=" * 65 + "\n")

    conn.close()


if __name__ == "__main__":
    run_analysis()
