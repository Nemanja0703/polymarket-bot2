"""
staleness.py — Hard staleness enforcement.

Every piece of data used in a decision has a TTL.
If ANY data is stale when a decision is being made, the entire pipeline
aborts immediately. No exceptions, no partial decisions.

Usage:
    guard = PipelineGuard()             # starts the pipeline clock
    guard.check("MARKET_FETCH", data_ts, config.MARKET_DATA_TTL)
    guard.check("CANDLE", candle_ts, config.CANDLE_TTL)
    guard.check("HOLDERS", holder_ts, config.HOLDER_DATA_TTL)
    # ... all checks pass → safe to execute
    guard.check_budget()                # final: did we stay within total time?
"""
import time
import logging

log = logging.getLogger(__name__)

class StaleDataError(Exception):
    """Raised when any data exceeds its TTL. Caller should abort and log."""
    def __init__(self, stage: str, age_seconds: float, ttl: int):
        self.stage = stage
        self.age   = age_seconds
        self.ttl   = ttl
        super().__init__(
            f"STALE_DATA_ABORT at stage={stage}: "
            f"data is {age_seconds:.1f}s old, TTL={ttl}s"
        )

class BudgetExceededError(Exception):
    """Raised when total pipeline elapsed time exceeds PIPELINE_BUDGET_SECONDS."""
    def __init__(self, elapsed: float, budget: int):
        self.elapsed = elapsed
        self.budget  = budget
        super().__init__(
            f"BUDGET_EXCEEDED: {elapsed:.1f}s elapsed, budget={budget}s"
        )

class ResolutionTooCloseError(Exception):
    """Raised when market is too close to resolution to safely enter."""
    def __init__(self, seconds_left: float, min_required: int):
        self.seconds_left = seconds_left
        self.min_required = min_required
        super().__init__(
            f"RESOLUTION_TOO_CLOSE: {seconds_left:.0f}s left, "
            f"min required={min_required}s"
        )


class PipelineGuard:
    """
    Instantiate at the start of each decision cycle.
    Tracks wall-clock time and validates data freshness at each stage.
    """

    def __init__(self, budget_seconds: int):
        self.budget    = budget_seconds
        self.started   = time.time()
        self.checkpoints: list[dict] = []

    def elapsed(self) -> float:
        return time.time() - self.started

    def check_data_freshness(self, stage: str, fetched_at_ts: float, ttl_seconds: int):
        """
        fetched_at_ts: unix timestamp (float) when the data was retrieved.
        ttl_seconds: max allowed age.
        Raises StaleDataError if data is too old.
        """
        now = time.time()
        age = now - fetched_at_ts
        checkpoint = {
            "stage":        stage,
            "age_seconds":  round(age, 2),
            "ttl":          ttl_seconds,
            "elapsed_ms":   int(self.elapsed() * 1000),
            "passed":       age <= ttl_seconds,
        }
        self.checkpoints.append(checkpoint)

        if age > ttl_seconds:
            log.warning(
                "[STALENESS] %s | data_age=%.1fs ttl=%ds → ABORT",
                stage, age, ttl_seconds
            )
            raise StaleDataError(stage, age, ttl_seconds)

        log.debug(
            "[STALENESS] %s | data_age=%.1fs ttl=%ds → OK  elapsed=%.1fs",
            stage, age, ttl_seconds, self.elapsed()
        )

    def check_budget(self):
        """
        Call before actually executing/logging the trade.
        Raises BudgetExceededError if total pipeline time is over budget.
        """
        elapsed = self.elapsed()
        if elapsed > self.budget:
            log.warning(
                "[STALENESS] BUDGET_EXCEEDED | elapsed=%.1fs budget=%ds",
                elapsed, self.budget
            )
            raise BudgetExceededError(elapsed, self.budget)
        log.debug(
            "[STALENESS] Budget OK | elapsed=%.1fs budget=%ds remaining=%.1fs",
            elapsed, self.budget, self.budget - elapsed
        )

    def check_resolution_window(self, market_end_ts: float, min_seconds: int):
        """
        Abort if market is within min_seconds of resolution.
        market_end_ts: unix timestamp of market resolution.
        """
        now          = time.time()
        seconds_left = market_end_ts - now

        if seconds_left < min_seconds:
            log.warning(
                "[STALENESS] RESOLUTION_TOO_CLOSE | %.0fs left, min=%ds",
                seconds_left, min_seconds
            )
            raise ResolutionTooCloseError(seconds_left, min_seconds)

        log.debug(
            "[STALENESS] Resolution window OK | %.0fs left (min=%ds)",
            seconds_left, min_seconds
        )

    def summary(self) -> dict:
        return {
            "total_elapsed_ms": int(self.elapsed() * 1000),
            "budget_seconds":   self.budget,
            "checkpoints":      self.checkpoints,
        }


def now_ts() -> float:
    """Convenience: current unix timestamp."""
    return time.time()


def age_of(fetched_at_ts: float) -> float:
    """How old is this data in seconds."""
    return time.time() - fetched_at_ts


def is_fresh(fetched_at_ts: float, ttl_seconds: int) -> bool:
    """Non-raising freshness check — use for pre-flight checks."""
    return age_of(fetched_at_ts) <= ttl_seconds
