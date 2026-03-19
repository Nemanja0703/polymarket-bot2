"""
intelligence/claude_gate.py — Gate 5: Claude independent analysis.

Claude receives the full context and makes its OWN prediction.
It does not just validate the copy — it acts as an independent analyst.
Only if Claude's direction agrees with the consensus AND confidence >= threshold
does the trade proceed.

The evaluation is timestamped. If it takes too long, the pipeline guard
will catch it via CLAUDE_STALE.
"""
import time
import json
import logging
import anthropic

import shared.config as cfg

log = logging.getLogger(__name__)

_client = None

def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=cfg.ANTHROPIC_API_KEY)
    return _client


SYSTEM_PROMPT = """You are an independent prediction market analyst.
You will be given data about a 5-minute binary crypto market on Polymarket
(Bitcoin/Ethereum/Solana Up or Down).

Your job is to make YOUR OWN prediction — not to validate what others are doing.
Analyse the data independently and decide: will the price go UP or DOWN in the
next 5 minutes?

You must respond with ONLY valid JSON in this exact format:
{
  "direction": "UP" or "DOWN",
  "confidence": <integer 1-10>,
  "reasoning": "<one sentence max>"
}

Confidence guide:
  1-4: low confidence, lean one way but uncertain
  5-6: moderate, some signal but mixed
  7-8: solid signal, multiple factors align
  9-10: very high conviction, strong alignment across all factors

Be honest about uncertainty. A 5 is not a failure — it means the data is mixed.
Never output anything outside the JSON block."""


def _build_prompt(market: dict, holders: dict, momentum: dict, consensus_side: str) -> str:
    asset        = market.get("asset", "BTC")
    seconds_left = market.get("seconds_left", 0)
    price        = momentum.get("last_close", 0)
    mom_dir      = momentum.get("direction", "FLAT")
    mom_strength = momentum.get("strength", 0)
    consecutive  = momentum.get("consecutive", 0)

    q_up   = holders.get("qualified_up", [])
    q_down = holders.get("qualified_down", [])
    up_pct = holders.get("up_qualified_pct", 0)
    dn_pct = holders.get("down_qualified_pct", 0)

    top_up_scores   = sorted([h.get("composite_score", 0) for h in q_up],   reverse=True)[:3]
    top_down_scores = sorted([h.get("composite_score", 0) for h in q_down], reverse=True)[:3]

    return f"""Asset: {asset}
Market: {market.get("question", "")}
Seconds until resolution: {seconds_left:.0f}
Current {asset} price: ${price:,.2f}

Candle momentum ({momentum.get("tf_minutes", "?")}m timeframe):
  Direction: {mom_dir}
  Strength: {mom_strength:.0%}
  Consecutive same-direction candles: {consecutive}

Qualified traders on UP side: {len(q_up)} traders
  Share concentration: {up_pct:.1%} of all UP shares
  Top trader scores: {top_up_scores}

Qualified traders on DOWN side: {len(q_down)} traders
  Share concentration: {dn_pct:.1%} of all DOWN shares
  Top trader scores: {top_down_scores}

Current copy consensus: {consensus_side}

Analyse all factors and give YOUR independent prediction."""


def evaluate(market: dict, holders: dict, momentum: dict, side: str) -> dict:
    """
    Run Claude Gate 5 evaluation.

    Returns dict:
    {
        "direction":    "UP" | "DOWN",
        "confidence":   int (1-10),
        "reasoning":    str,
        "evaluated_at": float (unix ts),
        "raw":          str (full response for logging),
    }
    On any error, returns low-confidence SKIP signal.
    """
    start = time.time()

    try:
        prompt = _build_prompt(market, holders, momentum, side)
        client = _get_client()

        response = client.messages.create(
            model=cfg.CLAUDE_MODEL,
            max_tokens=200,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )

        raw_text = response.content[0].text.strip()

        # Strip markdown fences if present
        if raw_text.startswith("```"):
            raw_text = raw_text.split("```")[1]
            if raw_text.startswith("json"):
                raw_text = raw_text[4:]
            raw_text = raw_text.strip()

        parsed = json.loads(raw_text)

        direction  = str(parsed.get("direction", "")).upper()
        confidence = int(parsed.get("confidence", 0))
        reasoning  = str(parsed.get("reasoning", ""))

        if direction not in ("UP", "DOWN"):
            raise ValueError(f"Invalid direction: {direction}")
        if not 1 <= confidence <= 10:
            raise ValueError(f"Invalid confidence: {confidence}")

        elapsed = time.time() - start
        log.info(
            "[Claude] direction=%s confidence=%d elapsed=%.1fs | %s",
            direction, confidence, elapsed, reasoning[:80]
        )

        return {
            "direction":    direction,
            "confidence":   confidence,
            "reasoning":    reasoning,
            "evaluated_at": start,   # use start time so staleness measures from when eval began
            "elapsed_s":    round(elapsed, 2),
            "raw":          raw_text,
        }

    except json.JSONDecodeError as e:
        log.error("[Claude] JSON parse error: %s | raw=%s", e, raw_text[:200] if 'raw_text' in dir() else "")
    except Exception as e:
        log.error("[Claude] Evaluation failed: %s", e)

    # Fallback: low confidence, same direction as consensus (won't pass gate)
    return {
        "direction":    side,
        "confidence":   0,
        "reasoning":    "evaluation_failed",
        "evaluated_at": start,
        "elapsed_s":    round(time.time() - start, 2),
        "raw":          "",
    }
