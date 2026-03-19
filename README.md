# Polymarket Bot 2 — 5-Min Crypto Binary Copy Trader

## Architecture

```
discovery/
  crawler.py     — Phase 1: broad scan, no filters, collect everything
  analyser.py    — Phase 2: distribution report, suggests thresholds
  scorer.py      — Phase 3: score wallets, build tiered library

data/
  market_watcher.py  — finds current live BTC/ETH/SOL 5-min market
  holder_scanner.py  — top holders with position concentration
  binance.py         — candle fetcher (5/10/15/30/60m), TTL enforced

intelligence/
  gate_engine.py     — all 5 gates, staleness checked at every step
  claude_gate.py     — Gate 5: Claude independent analysis

paper_trader/
  paper_trader.py    — main loop, 5 TF variant accounts
  analyser.py        — results, rejection breakdown, TF recommendation

shared/
  staleness.py       — TTL enforcement, pipeline budget, abort logic
  config.py          — all env vars, sizing tiers
  db.py              — SQLite schema (9 tables)
  risk_engine.py     — per-account streak / drawdown / dead rules
```

## Run Order

### Step 1 — Setup

```cmd
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
notepad .env        ← add ANTHROPIC_API_KEY
```

### Step 2 — Discovery Phase 1: Broad Scan

```cmd
python -m discovery.crawler
```

Crawls every wallet that ever traded 5-min BTC/ETH/SOL markets.
No filters. Takes 20–60 min depending on data volume.
Stores everything in db/bot2.db.

To test with a small sample first:
```cmd
python -m discovery.crawler --max-markets 20
```

### Step 3 — Discovery Phase 2: Distribution Analysis

```cmd
python -m discovery.analyser
```

Reads the raw data and prints:
- Win rate distribution
- Where natural clusters form
- Suggested threshold values

READ THIS OUTPUT carefully before setting thresholds.

### Step 4 — Set Thresholds

Open .env and update the filter values based on the analyser output.
Then set:
```
QUALITY_FILTERS_ENABLED=true
```

### Step 5 — Discovery Phase 3: Score and Tier Wallets

```cmd
python -m discovery.scorer
```

Computes 6-factor composite scores for all wallets.
Builds the active_library table with Tier 1 and Tier 2 wallets.

### Step 6 — Paper Trading

```cmd
python -m paper_trader.paper_trader
```

Runs 5 accounts simultaneously (one per TF variant: 5/10/15/30/60m candles).
Leave running for 5–7 days minimum.

Check results anytime in a second terminal:
```cmd
python -m paper_trader.analyser
```

### Step 7 — Go Live (after paper gate passes)

Gate criteria: any TF variant shows >52% win rate with positive P&L.

1. Add `POLYMARKET_PRIVATE_KEY` to .env
2. Set `MODE=live`
3. Note which TF variant won — set `TF_VARIANTS=<best_tf>` to run only that one
4. Re-run: `python -m paper_trader.paper_trader`

---

## Key Design Principles

**Staleness is a hard abort.** Every piece of data has a TTL.
If data is older than its TTL when a decision is being made, the trade is aborted.
No exceptions. Logged as STALE_DATA_ABORT.

**Pipeline has a 90-second total budget.** If the entire decision cycle
(market fetch → holders → candles → Claude) takes longer than 90 seconds,
the trade is aborted. 5-min markets cannot tolerate slow decisions.

**Discovery is broad first.** QUALITY_FILTERS_ENABLED=false during crawl.
You cannot set good thresholds without seeing the actual distribution.

**6-factor scoring catches lucky streaks.** A trader who hit one big win
will fail the consistency_index check. A trader who bets bigger when they
know more will score higher on size_conviction.

---

## .env Quick Reference

```
QUALITY_FILTERS_ENABLED=false    # false during discovery, true for live trading
ANTHROPIC_API_KEY=sk-ant-...
TARGET_ASSETS=BTC,ETH,SOL
TF_VARIANTS=5,10,15,30,60        # candle minutes, one account per variant
PAPER_ACCOUNT_BALANCE=20.0
MODE=paper                       # paper | live
```
