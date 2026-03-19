"""
discovery/crawler.py — Phase 1: Broad scan.

KEY FIXES vs v1:
  - Markets are saved to DB AS THEY ARE DISCOVERED — restart resumes from
    last saved offset, not from zero
  - Two-phase: Phase A discovers and saves all market IDs, Phase B collects
    trades. If interrupted mid-Phase-B, restart skips already-done markets.
  - Smart stopping: once the Gamma API returns pages with 0 matching markets
    for N consecutive pages, assume we have passed the relevant section.
  - --sample flag limits Phase B (trade collection) not Phase A

Run:
    python -m discovery.crawler              # full run
    python -m discovery.crawler --sample 500 # discover all, pull trades for 500
    python -m discovery.crawler --phase a    # only Phase A (market discovery)
    python -m discovery.crawler --phase b    # only Phase B (trade collection)
"""
import time
import logging
import argparse
import requests
from datetime import datetime

from shared.db import get_conn, init_db
import shared.config as cfg

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S"
)
log = logging.getLogger(__name__)

GAMMA_URL = "https://gamma-api.polymarket.com"
DATA_URL  = "https://data-api.polymarket.com"
SESS      = requests.Session()
SESS.headers["User-Agent"] = "polymarket-research-bot/1.0"

ASSET_PATTERNS = {
    "BTC": ["bitcoin", "btc"],
    "ETH": ["ethereum", "eth"],
    "SOL": ["solana", "sol"],
}
TIMEFRAME_KEYWORDS = ["5-min", "5 min", "5min", "5 minute", "up or down"]


def _get(url, params=None, retries=3, delay=2):
    for attempt in range(retries):
        try:
            r = SESS.get(url, params=params, timeout=15)
            if r.status_code == 200:
                return r.json()
            log.warning("[HTTP] %s %s attempt %d/%d", r.status_code, url, attempt+1, retries)
        except KeyboardInterrupt:
            raise
        except Exception as e:
            log.warning("[HTTP] %s attempt %d/%d", e, attempt+1, retries)
        if attempt < retries - 1:
            time.sleep(delay)
    return None


def classify_asset(q: str):
    ql = q.lower()
    for asset, kws in ASSET_PATTERNS.items():
        if any(k in ql for k in kws):
            return asset
    return None


def is_5min(q: str) -> bool:
    ql = q.lower()
    return any(k in ql for k in TIMEFRAME_KEYWORDS)


def _parse_ts(val):
    if not val:
        return None
    try:
        s = str(val)
        if s.replace(".", "").isdigit():
            return int(float(s))
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except Exception:
        return None


def _ensure_queue_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS _market_queue (
            market_id   TEXT PRIMARY KEY,
            question    TEXT,
            asset       TEXT,
            closed      INTEGER DEFAULT 0,
            winner      TEXT,
            end_ts      INTEGER,
            done        INTEGER DEFAULT 0
        )
    """)
    conn.commit()


# ── Phase A: Discover and save all market IDs ─────────────────────

def phase_a_discover(conn) -> int:
    _ensure_queue_table(conn)

    # Resume from last saved offset
    row = conn.execute(
        "SELECT detail FROM discovery_log WHERE event='PAGE_SAVED' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    resume_offset = int(row[0]) if row else 0

    already = {r[0] for r in conn.execute(
        "SELECT market_id FROM _market_queue"
    ).fetchall()}

    if resume_offset > 0:
        log.info("[PhaseA] Resuming from offset=%d (%d markets saved so far)",
                 resume_offset, len(already))
    else:
        log.info("[PhaseA] Starting fresh — will skip to offset=50000 where 5-min markets begin")

    # 5-min crypto markets only appear from ~offset 50000 onwards
    # (API returns oldest-first; early offsets are 2020-2023 politics/sports)
    START_OFFSET = 50000
    if resume_offset == 0:
        log.info("[PhaseA] Skipping to offset=%d (5-min markets start here)", START_OFFSET)
        resume_offset = START_OFFSET

    offset      = resume_offset
    page_size   = 500
    empty_pages = 0
    MAX_EMPTY   = 20   # wider tolerance since markets are mixed in with other content
    total       = len(already)

    while True:
        data = _get(f"{GAMMA_URL}/markets", params={"limit": page_size, "offset": offset})

        if data is None:
            log.warning("[PhaseA] API error at offset=%d, waiting 5s", offset)
            time.sleep(5)
            continue

        items = data if isinstance(data, list) else data.get("data", [])
        if not items:
            log.info("[PhaseA] Empty response at offset=%d — end of data", offset)
            break

        found = 0
        for m in items:
            q     = m.get("question", "")
            asset = classify_asset(q)
            mid   = m.get("conditionId") or m.get("id", "")

            if not mid or not asset or not is_5min(q):
                continue
            if mid in already:
                continue

            closed   = bool(m.get("closed", False))
            outcomes = m.get("outcomes", [])
            prices   = m.get("outcomePrices", [])
            end_ts   = _parse_ts(m.get("endDate") or m.get("endDateIso"))

            winner = None
            if closed and outcomes and prices:
                try:
                    pf = [float(p) for p in prices]
                    wi = pf.index(max(pf))
                    if max(pf) >= 0.9:
                        winner = outcomes[wi]
                except Exception:
                    pass

            conn.execute("""
                INSERT OR IGNORE INTO _market_queue
                    (market_id, question, asset, closed, winner, end_ts, done)
                VALUES (?,?,?,?,?,?,0)
            """, (mid, q, asset, int(closed), winner, end_ts))

            already.add(mid)
            found += 1
            total += 1

        # Save progress checkpoint — this is what makes restarts work
        conn.execute(
            "INSERT INTO discovery_log (ts, event, detail) VALUES (?,?,?)",
            (int(time.time()), "PAGE_SAVED", str(offset + page_size))
        )
        conn.commit()

        log.info("[PhaseA] offset=%-8d +%-4d markets | total=%d",
                 offset, found, total)

        if found == 0:
            empty_pages += 1
            if empty_pages >= MAX_EMPTY:
                log.info("[PhaseA] %d consecutive zero pages — stopping scan", MAX_EMPTY)
                break
        else:
            empty_pages = 0

        if len(items) < page_size:
            break

        offset += page_size
        time.sleep(0.25)

    conn.execute(
        "INSERT INTO discovery_log (ts, event, detail) VALUES (?,?,?)",
        (int(time.time()), "PHASE_A_DONE", str(total))
    )
    conn.commit()
    log.info("[PhaseA] Done — %d markets queued", total)
    return total


# ── Phase B: Collect trades ───────────────────────────────────────

def infer_winner_from_trades(trades: list[dict]) -> str | None:
    """
    When the Gamma API doesn't give us outcomePrices, infer the winner
    from the trade records themselves. Polymarket trade records include
    a 'outcome' field (e.g. 'Up', 'Down') and we can check the final
    price approaching 1.0 via the price field on the last trades.
    """
    if not trades:
        return None
    # Look at trades with price close to 1.0 — those are on the winning side
    for t in reversed(trades):
        price = float(t.get("price") or 0)
        if price >= 0.90:
            outcome = str(t.get("outcome") or t.get("side") or "").strip()
            if outcome:
                return outcome
        if price <= 0.10:
            # Near zero = losing side, find the other outcome
            outcome = str(t.get("outcome") or "").strip()
            all_outcomes = {str(tr.get("outcome","")).strip() for tr in trades if tr.get("outcome")}
            other = [o for o in all_outcomes if o and o != outcome]
            if other:
                return other[0]
    return None


def resolve_outcome(trade, winner):
    side    = str(trade.get("side", "")).upper()
    outcome = str(trade.get("outcome", "")).upper()
    if not winner:
        return "PENDING"
    if side == "BUY":
        return "WIN" if outcome.upper() == str(winner).upper() else "LOSS"
    return "PENDING"


def fetch_trades(market_id: str) -> list[dict]:
    trades = []
    offset = 0
    while True:
        data = _get(f"{DATA_URL}/trades", params={
            "market": market_id, "limit": 500, "offset": offset
        })
        if not data:
            break
        items = data if isinstance(data, list) else data.get("data", [])
        if not items:
            break
        trades.extend(items)
        if len(items) < 500:
            break
        offset += 500
        time.sleep(0.15)
    return trades


def phase_b_collect(conn, sample: int | None = None):
    _ensure_queue_table(conn)

    pending = conn.execute("""
        SELECT market_id, question, asset, winner, end_ts, closed
        FROM _market_queue WHERE done=0
        ORDER BY closed DESC, end_ts ASC
    """).fetchall()

    if not pending:
        log.info("[PhaseB] No pending markets. Run Phase A first.")
        return

    if sample:
        pending = list(pending[:sample])
        log.info("[PhaseB] Sample=%d markets", len(pending))
    else:
        log.info("[PhaseB] Collecting trades for %d markets...", len(pending))

    for i, row in enumerate(pending, 1):
        mid      = row["market_id"]
        question = row["question"] or ""
        asset    = row["asset"]    or "OTHER"
        winner   = row["winner"]
        end_ts   = row["end_ts"]

        log.info("[%d/%d] %s | %s", i, len(pending), asset, question[:65])

        trades = fetch_trades(mid)
        log.info("  → %d trades", len(trades))

        # If Gamma API didn't give us a winner, try inferring from trade prices
        if not winner and trades:
            winner = infer_winner_from_trades(trades)
            if winner:
                log.debug("  [Winner inferred from prices: %s]", winner)

        for t in trades:
            wallet = t.get("maker") or t.get("proxyWallet", "")
            if not wallet:
                continue

            entered_ts = _parse_ts(
                t.get("timestamp") or t.get("matchTime") or t.get("createdAt")
            )
            side     = str(t.get("side", "")).upper()
            size_usd = float(t.get("usdcSize") or t.get("amount") or 0)
            price    = float(t.get("price") or 0)
            outcome  = resolve_outcome(t, winner)

            conn.execute("""
                INSERT INTO wallets (address, first_seen, last_seen, total_trades)
                VALUES (?,?,?,0)
                ON CONFLICT(address) DO UPDATE SET
                    last_seen=MAX(last_seen, excluded.last_seen)
            """, (wallet,
                  entered_ts or int(time.time()),
                  entered_ts or int(time.time())))

            try:
                conn.execute("""
                    INSERT OR IGNORE INTO raw_trades
                        (wallet, market_id, asset, side, size_usd, price,
                         outcome, resolved_at, entered_at, market_question)
                    VALUES (?,?,?,?,?,?,?,?,?,?)
                """, (wallet, mid, asset, side, size_usd, price,
                      outcome, end_ts, entered_ts, question))
            except Exception as e:
                log.debug("[DB] %s", e)

        conn.execute("UPDATE _market_queue SET done=1 WHERE market_id=?", (mid,))
        conn.execute(
            "INSERT INTO discovery_log (ts, event, detail) VALUES (?,?,?)",
            (int(time.time()), "MARKET_DONE", mid)
        )

        if i % 25 == 0:
            conn.execute("""
                UPDATE wallets SET total_trades=(
                    SELECT COUNT(*) FROM raw_trades WHERE wallet=wallets.address
                )
            """)
            conn.commit()
            wc = conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0]
            tc = conn.execute("SELECT COUNT(*) FROM raw_trades").fetchone()[0]
            log.info("  [DB] wallets=%d  trades=%d", wc, tc)
        else:
            conn.commit()

        time.sleep(0.4)

    # Final update
    conn.execute("""
        UPDATE wallets SET total_trades=(
            SELECT COUNT(*) FROM raw_trades WHERE wallet=wallets.address
        )
    """)
    conn.commit()

    wc  = conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0]
    tc  = conn.execute("SELECT COUNT(*) FROM raw_trades").fetchone()[0]
    awr = conn.execute(
        "SELECT AVG(CASE WHEN outcome='WIN' THEN 1.0 ELSE 0.0 END) "
        "FROM raw_trades WHERE outcome!='PENDING'"
    ).fetchone()[0]

    log.info("=" * 60)
    log.info("  CRAWL COMPLETE")
    log.info("  Wallets : %d", wc)
    log.info("  Trades  : %d", tc)
    log.info("  Avg WR  : %.1f%%", (awr or 0) * 100)
    log.info("=" * 60)
    log.info("  Next: python -m discovery.analyser")

    conn.execute(
        "INSERT INTO discovery_log (ts, event, detail) VALUES (?,?,?)",
        (int(time.time()), "CRAWL_DONE", f"wallets={wc} trades={tc}")
    )
    conn.commit()


# ── Entry point ───────────────────────────────────────────────────

def run_crawler(sample: int | None = None, phase: str = "both"):
    init_db()
    conn = get_conn()

    log.info("=" * 60)
    log.info("  DISCOVERY CRAWLER  |  phase=%s  sample=%s", phase, sample or "all")
    log.info("  Quality filters: %s",
             "ON" if cfg.QUALITY_FILTERS_ENABLED else "OFF (collecting everything)")
    log.info("=" * 60)

    if phase in ("both", "a"):
        done = conn.execute(
            "SELECT id FROM discovery_log WHERE event='PHASE_A_DONE' LIMIT 1"
        ).fetchone()
        if done:
            n = conn.execute("SELECT COUNT(*) FROM _market_queue").fetchone()[0]
            log.info("[PhaseA] Already complete (%d markets). Skipping to Phase B.", n)
        else:
            phase_a_discover(conn)

    if phase in ("both", "b"):
        phase_b_collect(conn, sample=sample)

    conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", type=int, default=None,
                        help="Only pull trades for this many markets (Phase B)")
    parser.add_argument("--phase", choices=["a", "b", "both"], default="both",
                        help="a=discover only  b=collect only  both=full run")
    args = parser.parse_args()
    run_crawler(sample=args.sample, phase=args.phase)
