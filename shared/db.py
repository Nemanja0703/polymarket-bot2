"""
db.py — SQLite schema and connection helper.
Tables:
  wallets              — every wallet ever seen in 5-min crypto markets
  raw_trades           — every individual trade by every wallet (unfiltered)
  wallet_scores        — computed 6-factor scores per wallet per asset
  active_library       — tiered copy list (only populated when filters enabled)
  market_snapshots     — timestamped market state (for staleness checks)
  holder_snapshots     — timestamped holder positions per market
  paper_trades         — simulated trade log per account/variant
  account_state        — balance, drawdown, streak per account
  pipeline_log         — every decision cycle with abort reasons
  discovery_log        — crawl progress tracking
"""
import sqlite3, os

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "db", "bot2.db")

def get_conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    conn = get_conn()
    c = conn.cursor()

    c.executescript("""
    -- ── Wallets ────────────────────────────────────────────
    CREATE TABLE IF NOT EXISTS wallets (
        address         TEXT PRIMARY KEY,
        first_seen      INTEGER,           -- unix ts
        last_seen       INTEGER,
        total_trades    INTEGER DEFAULT 0,
        notes           TEXT               -- for manual annotations
    );

    -- ── Raw trades (one row per resolved trade) ───────────
    CREATE TABLE IF NOT EXISTS raw_trades (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        wallet          TEXT NOT NULL,
        market_id       TEXT NOT NULL,
        asset           TEXT,              -- BTC / ETH / SOL / OTHER
        side            TEXT,              -- UP / DOWN
        size_usd        REAL,
        price           REAL,
        outcome         TEXT,              -- WIN / LOSS / PENDING
        resolved_at     INTEGER,           -- unix ts
        entered_at      INTEGER,
        market_question TEXT,
        UNIQUE(wallet, market_id)
    );
    CREATE INDEX IF NOT EXISTS idx_rt_wallet  ON raw_trades(wallet);
    CREATE INDEX IF NOT EXISTS idx_rt_asset   ON raw_trades(asset);
    CREATE INDEX IF NOT EXISTS idx_rt_outcome ON raw_trades(outcome);

    -- ── Wallet scores (recomputed periodically) ───────────
    CREATE TABLE IF NOT EXISTS wallet_scores (
        wallet              TEXT NOT NULL,
        asset               TEXT NOT NULL,   -- BTC / ETH / SOL / ALL
        win_rate            REAL,
        total_resolved      INTEGER,
        consistency_index   REAL,            -- std-dev of rolling-20 win rates
        cold_streak         INTEGER,         -- max consecutive losses
        recency_alignment   REAL,            -- last-30 wr minus all-time wr
        asset_win_rate      REAL,
        size_conviction     REAL,            -- weighted wr minus unweighted wr
        composite_score     REAL,
        tier                INTEGER,         -- 1 / 2 / 3 / NULL (unscored)
        scored_at           INTEGER,         -- unix ts of last score computation
        PRIMARY KEY (wallet, asset)
    );

    -- ── Active library (filtered copy list) ───────────────
    CREATE TABLE IF NOT EXISTS active_library (
        wallet          TEXT NOT NULL,
        asset           TEXT NOT NULL,
        tier            INTEGER,
        composite_score REAL,
        updated_at      INTEGER,
        PRIMARY KEY (wallet, asset)
    );

    -- ── Market snapshots ──────────────────────────────────
    CREATE TABLE IF NOT EXISTS market_snapshots (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        market_id       TEXT NOT NULL,
        asset           TEXT,
        question        TEXT,
        end_time        INTEGER,           -- unix ts of resolution
        fetched_at      INTEGER,           -- unix ts of this snapshot
        volume_usd      REAL,
        outcome_up_price   REAL,
        outcome_down_price REAL
    );
    CREATE INDEX IF NOT EXISTS idx_ms_market ON market_snapshots(market_id, fetched_at DESC);

    -- ── Holder snapshots ──────────────────────────────────
    CREATE TABLE IF NOT EXISTS holder_snapshots (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        market_id       TEXT NOT NULL,
        wallet          TEXT NOT NULL,
        side            TEXT,              -- UP / DOWN
        shares          REAL,
        size_usd        REAL,
        fetched_at      INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_hs_market ON holder_snapshots(market_id, fetched_at DESC);

    -- ── Paper trades ──────────────────────────────────────
    CREATE TABLE IF NOT EXISTS paper_trades (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id      TEXT NOT NULL,     -- e.g. "TF5_btc"
        market_id       TEXT,
        asset           TEXT,
        side            TEXT,
        size_usd        REAL,
        entry_price     REAL,
        exit_price      REAL,
        outcome         TEXT,              -- WIN / LOSS / OPEN / EXPIRED
        pnl             REAL,
        opened_at       INTEGER,
        closed_at       INTEGER,
        skip_reason     TEXT               -- populated if trade was NOT taken
    );
    CREATE INDEX IF NOT EXISTS idx_pt_account ON paper_trades(account_id);

    -- ── Account state ─────────────────────────────────────
    CREATE TABLE IF NOT EXISTS account_state (
        account_id          TEXT PRIMARY KEY,
        tf_minutes          INTEGER,
        asset               TEXT,
        balance             REAL,
        peak_balance        REAL,
        consecutive_losses  INTEGER DEFAULT 0,
        paused_until        INTEGER DEFAULT 0,   -- unix ts
        status              TEXT DEFAULT 'active' -- active / paused / dead
    );

    -- ── Pipeline log ──────────────────────────────────────
    CREATE TABLE IF NOT EXISTS pipeline_log (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        ts              INTEGER,
        market_id       TEXT,
        asset           TEXT,
        stage           TEXT,              -- MARKET_FETCH / HOLDER_SCAN / GATE1..5 / EXECUTE / ABORT
        result          TEXT,              -- PASS / FAIL / ABORT
        reason          TEXT,              -- e.g. STALE_DATA / NO_CONSENSUS / CLAUDE_SKIP
        elapsed_ms      INTEGER            -- ms since pipeline start for this cycle
    );
    CREATE INDEX IF NOT EXISTS idx_pl_ts ON pipeline_log(ts DESC);

    -- ── Discovery log ─────────────────────────────────────
    CREATE TABLE IF NOT EXISTS discovery_log (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        ts              INTEGER,
        event           TEXT,              -- CRAWL_START / PAGE_FETCHED / WALLET_SAVED / CRAWL_DONE
        detail          TEXT
    );
    """)

    conn.commit()
    conn.close()
    print("[DB] Initialised at", DB_PATH)
