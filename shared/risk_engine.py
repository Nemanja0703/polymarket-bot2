"""
risk_engine.py — Per-account risk state machine.

States: active → paused → active  (recoverable)
                → dead             (permanent, requires manual reset)

All state persists in the account_state table.
"""
import time
import logging
from shared.db import get_conn
import shared.config as cfg

log = logging.getLogger(__name__)


def init_account(account_id: str, tf_minutes: int, asset: str):
    """Create account row if it doesn't exist."""
    conn = get_conn()
    conn.execute("""
        INSERT OR IGNORE INTO account_state
            (account_id, tf_minutes, asset, balance, peak_balance,
             consecutive_losses, paused_until, status)
        VALUES (?, ?, ?, ?, ?, 0, 0, 'active')
    """, (account_id, tf_minutes, asset, cfg.PAPER_BALANCE, cfg.PAPER_BALANCE))
    conn.commit()
    conn.close()


def get_state(account_id: str) -> dict | None:
    conn = get_conn()
    row  = conn.execute(
        "SELECT * FROM account_state WHERE account_id=?", (account_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def is_tradeable(account_id: str) -> tuple[bool, str]:
    """
    Returns (can_trade: bool, reason: str).
    Checks: dead / paused / drawdown limit.
    """
    state = get_state(account_id)
    if not state:
        return False, "ACCOUNT_NOT_FOUND"

    if state["status"] == "dead":
        return False, "ACCOUNT_DEAD"

    if state["status"] == "paused":
        if time.time() < state["paused_until"]:
            remaining = int(state["paused_until"] - time.time())
            return False, f"PAUSED_{remaining}s_REMAINING"
        else:
            # pause expired — reactivate
            _set_status(account_id, "active", paused_until=0)

    return True, "OK"


def record_trade_result(account_id: str, won: bool, pnl: float):
    """
    Call after each trade resolves.
    Updates balance, streak, drawdown. Triggers pauses or death as needed.
    """
    state = get_state(account_id)
    if not state:
        log.error("record_trade_result: unknown account %s", account_id)
        return

    new_balance    = state["balance"] + pnl
    new_peak       = max(state["peak_balance"], new_balance)
    new_streak     = 0 if won else state["consecutive_losses"] + 1
    drawdown_pct   = (state["peak_balance"] - new_balance) / state["peak_balance"] if state["peak_balance"] > 0 else 0

    # Determine new status
    new_status     = "active"
    new_pause_until = 0

    if drawdown_pct >= cfg.ACCOUNT_DEAD_PCT:
        new_status = "dead"
        log.warning("[RISK] %s → DEAD | drawdown=%.1f%%", account_id, drawdown_pct * 100)

    elif drawdown_pct >= cfg.DRAWDOWN_PAUSE_PCT:
        new_status     = "paused"
        new_pause_until = int(time.time()) + cfg.DRAWDOWN_PAUSE_H * 3600
        log.warning(
            "[RISK] %s → PAUSED %dh (drawdown) | drawdown=%.1f%%",
            account_id, cfg.DRAWDOWN_PAUSE_H, drawdown_pct * 100
        )

    elif new_streak >= cfg.MAX_CONSEC_LOSSES:
        new_status     = "paused"
        new_pause_until = int(time.time()) + cfg.LOSS_STREAK_PAUSE_H * 3600
        log.warning(
            "[RISK] %s → PAUSED %dh (loss streak=%d)",
            account_id, cfg.LOSS_STREAK_PAUSE_H, new_streak
        )

    conn = get_conn()
    conn.execute("""
        UPDATE account_state
        SET balance=?, peak_balance=?, consecutive_losses=?,
            paused_until=?, status=?
        WHERE account_id=?
    """, (new_balance, new_peak, new_streak, new_pause_until, new_status, account_id))
    conn.commit()
    conn.close()

    log.info(
        "[RISK] %s | won=%s pnl=%.2f balance=%.2f streak=%d status=%s",
        account_id, won, pnl, new_balance, new_streak, new_status
    )


def _set_status(account_id: str, status: str, paused_until: int = 0):
    conn = get_conn()
    conn.execute(
        "UPDATE account_state SET status=?, paused_until=? WHERE account_id=?",
        (status, paused_until, account_id)
    )
    conn.commit()
    conn.close()
