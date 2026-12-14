"""agents/niche_discovery_agent.py
===================================
Hermes Niche-Discovery Agent

Role
----
Sits BEFORE research when the user supplies only a product_type (no query).
Generates candidate niches, scores each with the existing marketplace-signal
stack, and selects the best one using a bounded 3-attempt threshold ladder.

Workflow
--------
1. Generate NICHE_MAX_CANDIDATES candidate niches via LLM (structured JSON)
2. Sort by preliminary score, take top NICHE_MAX_TO_SCORE for real scoring
3. Score each candidate:
   - capture_marketplace_signals  (Etsy index + Trends + Sonar)
   - _call_synthesis_scorer       (grounded LLM interpretation)
   - _override_scores_with_real_data  (real data anchors scores)
4. Run 3-attempt threshold ladder:
   - Attempt 1: base threshold (NICHE_BASE_OPP_THRESHOLD, default 55)
   - Attempt 2: base - 2
   - Attempt 3: base - 3
   Select highest-opportunity passing candidate at the first tier that has any.
5. Persist DemandSignal + DemandRankSnapshot for every scored candidate
6. Emit:
   - niche.selected  (if a candidate passed)
   - niche.rejected  (if all 3 tiers failed; task stops cleanly)

Backward compatibility
----------------------
The manual path (pipeline.start with a non-empty query) bypasses this agent
entirely — the orchestrator routes it directly to handle_research as before.
"""

import json
import os
import time
import requests
from dotenv import load_dotenv

from bus import publish_event
from config import NICHE_FAILURE_COOLDOWN_DAYS
from db import SessionLocal
from niche_utils import (
    normalize_niche_key,
    record_niche_failure,
    get_blocked_niche_keys,
    cooldown_days_remaining,
)
from services.marketplace_signals import capture_marketplace_signals, build_evidence_summary
from agents.demand_agent import (
    _call_synthesis_scorer,
    _override_scores_with_real_data,
    _insert_demand_signal,
    _insert_rank_snapshot,
    _iso_now,
)

load_dotenv()

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
OPENROUTER_MODEL   = os.environ.get("OPENROUTER_MODEL", "openai/gpt-4.1-mini")

# ── Selection thresholds ──────────────────────────────────────────────────────
# Attempt 1: base. Attempt 2: base-2. Attempt 3: base-3. Hard stop after that.
NICHE_BASE_OPP_THRESHOLD = float(os.environ.get("NICHE_BASE_OPP_THRESHOLD", "55"))
NICHE_ATTEMPT2_OFFSET    = 2.0   # attempt2_threshold = base - 2
NICHE_ATTEMPT3_OFFSET    = 3.0   # attempt3_threshold = base - 3

# ── Volume controls ───────────────────────────────────────────────────────────
NICHE_MAX_CANDIDATES = int(os.environ.get("NICHE_MAX_CANDIDATES", "6"))
NICHE_MAX_TO_SCORE   = int(os.environ.get("NICHE_MAX_TO_SCORE", "4"))
NICHE_SCORE_DELAY    = int(os.environ.get("NICHE_SCORE_DELAY", "2"))

# ── Candidate-generation schema ───────────────────────────────────────────────
_CANDIDATE_SCHEMA = {
    "name": "niche_candidates",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "product_type": {"type": "string"},
            "candidates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "niche_name":    {"type": "string"},
                        "query":         {"type": "string"},
                        "angle":         {"type": "string"},
                        "buyer_intent":  {"type": "string"},
                        "prelim_score":  {"type": "integer"},
                    },
                    "required": ["niche_name", "query", "angle", "buyer_intent", "prelim_score"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["product_type", "candidates"],
        "additionalProperties": False,
    },
}


# ─────────────────────────────────────────────────────────────────────────────
# Step 1: candidate generation
# ─────────────────────────────────────────────────────────────────────────────

def _generate_candidates(product_type: str) -> list:
    """Call OpenRouter to generate NICHE_MAX_CANDIDATES niche candidates.

    Returns a list of candidate dicts with keys:
        niche_name, query, angle, buyer_intent, prelim_score
    """
    prompt = f"""You are a niche-selection agent for a print-on-demand Etsy business.
Your job is to generate {NICHE_MAX_CANDIDATES} commercially promising
niche/angle combinations for product_type="{product_type}".

Each candidate must represent a real buyer intent — someone who would
actually search Etsy for this product type in this niche.

Cover a diverse range of angles, including:
- fandom / pop culture (TV, movies, gaming, anime — use original angles, not IP)
- hobby / lifestyle (hiking, coffee, reading, plants, cats, dogs)
- profession / identity (nurse, teacher, engineer, programmer)
- giftable / occasion (birthday, graduation, wedding, baby shower)
- humor / personality
- sports / fitness
- home decor aesthetic (if applicable to product_type)

Rules:
- The query field must be a specific, Etsy-searchable phrase (3-7 words)
- prelim_score is your preliminary 1-10 estimate of commercial viability on Etsy
- Do not repeat the same angle twice
- Do not use copyrighted brand or character names
- Return exactly {NICHE_MAX_CANDIDATES} candidates
"""

    response = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": OPENROUTER_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": "You return only structured niche candidate lists as valid JSON.",
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": _CANDIDATE_SCHEMA,
            },
        },
        timeout=60,
    )
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    parsed = json.loads(content) if isinstance(content, str) else content
    return parsed.get("candidates", [])


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: score a single candidate
# ─────────────────────────────────────────────────────────────────────────────

def _score_candidate(candidate: dict, product_type: str, task_id) -> dict | None:
    """Score one candidate using the full marketplace-signal + synthesis stack.

    Returns an enriched dict with scoring fields, or None on failure.
    """
    query        = candidate["query"]
    niche_name   = candidate["niche_name"]
    buyer_intent = candidate.get("buyer_intent", "")

    try:
        ms = capture_marketplace_signals(query, product_type)
        evidence_summary = build_evidence_summary(ms)

        research_proxy = {
            "product_type":       product_type,
            "query":              query,
            "audience":           buyer_intent,
            "top_keywords":       [query],
            "recommended_option": {
                "name":   niche_name,
                "reason": candidate.get("angle", ""),
            },
        }

        llm_scores   = _call_synthesis_scorer(research_proxy, evidence_summary, ms)
        final_scores = _override_scores_with_real_data(llm_scores, ms)

        return {
            **candidate,
            "opportunity_score": float(final_scores.get("opportunity_score", 0)),
            "competition_score": float(final_scores.get("competition_score", 100)),
            "confidence_score":  float(final_scores.get("confidence_score", 0)),
            "bestseller_flag":   int(final_scores.get("bestseller_flag", 0)),
            "price_estimate":    float(final_scores.get("price_estimate", -1)),
            "rank_proxy_value":  ms.rank_proxy_value,
            "rank_proxy_label":  ms.rank_proxy_label,
            "risk_flags":        final_scores.get("risk_flags", []),
            "rationale":         final_scores.get("rationale", ""),
            "ms":                ms,
        }

    except Exception as exc:
        print(f"[NicheDiscovery] Error scoring candidate '{query}': {exc}")
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Step 3: 3-attempt threshold ladder
# ─────────────────────────────────────────────────────────────────────────────

def _run_threshold_ladder(scored_candidates: list) -> tuple:
    """Evaluate scored candidates against the 3-attempt threshold ladder.

    Returns:
        (selected_candidate | None, attempt_num, threshold_used, attempt_results)

    attempt_results is a list of dicts:
        [{"attempt": 1, "threshold": 55.0, "passing_count": N}, ...]
    """
    thresholds = [
        NICHE_BASE_OPP_THRESHOLD,
        NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET,
        NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET,
    ]

    attempt_results = []
    selected        = None
    winning_attempt = 0
    winning_threshold = thresholds[-1]

    for attempt_num, threshold in enumerate(thresholds, start=1):
        passing = [
            c for c in scored_candidates
            if c.get("opportunity_score", 0) >= threshold
        ]
        attempt_results.append({
            "attempt":       attempt_num,
            "threshold":     threshold,
            "passing_count": len(passing),
        })
        print(
            f"[NicheDiscovery] Attempt {attempt_num}: "
            f"threshold={threshold}, passing={len(passing)}"
        )
        if passing:
            selected = max(passing, key=lambda c: c.get("opportunity_score", 0))
            winning_attempt   = attempt_num
            winning_threshold = threshold
            print(
                f"[NicheDiscovery] Selected '{selected['niche_name']}' "
                f"(opp={selected['opportunity_score']:.1f}) on attempt {attempt_num}"
            )
            break

    return selected, winning_attempt, winning_threshold, attempt_results


# ─────────────────────────────────────────────────────────────────────────────
# Step 4: persist all scored candidates
# ─────────────────────────────────────────────────────────────────────────────

def _persist_candidates(
    db,
    task_id,
    product_type: str,
    scored_candidates: list,
    selected_query: str | None,
    captured_at: str,
) -> None:
    """Insert DemandSignal + DemandRankSnapshot for every scored candidate."""
    for candidate in scored_candidates:
        query      = candidate["query"]
        niche_name = candidate["niche_name"]
        ms         = candidate["ms"]
        outcome    = (
            "approved_for_design"
            if query == selected_query
            else "rejected_low_demand"
        )

        scores = {
            "opportunity_score":    candidate["opportunity_score"],
            "competition_score":    candidate["competition_score"],
            "confidence_score":     candidate["confidence_score"],
            "bestseller_flag":      candidate["bestseller_flag"],
            "price_estimate":       candidate["price_estimate"],
            "review_count_estimate": -1,
            "rating_estimate":       -1,
        }

        raw_metadata = {
            "niche_discovery": True,
            "niche_name":      niche_name,
            "angle":           candidate.get("angle", ""),
            "buyer_intent":    candidate.get("buyer_intent", ""),
            "rank_proxy_value": candidate["rank_proxy_value"],
            "rank_proxy_label": candidate["rank_proxy_label"],
        }

        signal_id = _insert_demand_signal(
            db=db,
            task_id=task_id,
            keyword=query,
            product_type=product_type,
            niche=niche_name,
            marketplace="etsy",
            scores=scores,
            outcome=outcome,
            rationale=candidate.get("rationale", ""),
            risk_flags=candidate.get("risk_flags", []),
            raw_metadata=raw_metadata,
            captured_at=captured_at,
        )

        _insert_rank_snapshot(
            db=db,
            keyword=query,
            product_type=product_type,
            niche=niche_name,
            marketplace="etsy",
            scores=scores,
            ms=ms,
            signal_id=signal_id,
            captured_at=captured_at,
        )


# ─────────────────────────────────────────────────────────────────────────────
# Failure-history cooldown (read + write)
# ─────────────────────────────────────────────────────────────────────────────

def _filter_by_failure_history(candidates: list, product_type: str) -> tuple:
    """Drop candidates whose niche_key failed within the cooldown window.

    Normalizes every candidate to its niche_key, queries niche_failures for
    matching rows for this product_type inside NICHE_FAILURE_COOLDOWN_DAYS, and
    removes the blocked candidates before scoring. Never crashes the pipeline on
    a history-read error — on failure it returns the candidates unfiltered.

    Returns (kept_candidates, all_blocked) where all_blocked is True only when
    there were candidates and every one of them was blocked.
    """
    if not candidates:
        return candidates, False

    try:
        db = SessionLocal()
        try:
            keys = [normalize_niche_key(c.get("query", "")) for c in candidates]
            blocked = get_blocked_niche_keys(
                db, product_type, keys, NICHE_FAILURE_COOLDOWN_DAYS
            )
        finally:
            db.close()
    except Exception as exc:
        print(f"[NicheDiscovery] Failure-history filter skipped (read error: {exc})")
        return candidates, False

    if not blocked:
        return candidates, False

    kept = []
    for c in candidates:
        key = normalize_niche_key(c.get("query", ""))
        row = blocked.get(key)
        if row is not None:
            remaining = cooldown_days_remaining(row, NICHE_FAILURE_COOLDOWN_DAYS)
            print(
                f"[NicheDiscovery] Candidate blocked by failure history: "
                f"niche_key={key!r} failure_reason={row.failure_reason!r} — "
                f"within {NICHE_FAILURE_COOLDOWN_DAYS}-day cooldown window "
                f"({remaining} days remaining)"
            )
        else:
            kept.append(c)

    return kept, len(kept) == 0


def _record_candidate_failures(db, product_type: str, scored_candidates: list) -> None:
    """Record a niche_failures row per scored candidate on the no-viable path.

    Idempotent: a duplicate (product_type, niche_key, failure_reason) is caught
    inside record_niche_failure and skipped without crashing.
    """
    for candidate in scored_candidates:
        niche_key = normalize_niche_key(candidate.get("query", ""))
        failure_score = candidate.get("opportunity_score")
        inserted = record_niche_failure(
            db=db,
            product_type=product_type,
            niche_key=niche_key,
            failure_reason="no_viable_niche_found",
            failure_score=failure_score,
        )
        if inserted:
            print(
                f"[NicheDiscovery] Recorded niche failure: niche_key={niche_key!r} "
                f"failure_reason='no_viable_niche_found' failure_score={failure_score}"
            )


# ─────────────────────────────────────────────────────────────────────────────
# Main entry point
# ─────────────────────────────────────────────────────────────────────────────

def handle_niche_discovery(event) -> None:
    """Orchestrator entry point: generate → score → select → emit.

    Emits exactly one of:
    - niche.selected   (a candidate cleared a threshold tier)
    - niche.rejected   (all 3 tiers failed; pipeline stops cleanly)
    """
    payload      = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
    product_type = payload.get("product_type", "").strip()
    task_id      = event.task_id

    if not product_type:
        print(f"[NicheDiscovery] ERROR: no product_type in payload for task {task_id}")
        publish_event(
            event_type="niche.rejected",
            source_agent="niche_discovery_agent",
            payload={
                "task_id":          task_id,
                "product_type":     product_type,
                "reason":           "missing_product_type",
                "attempt_results":  [],
                "thresholds_tried": [],
                "all_scored_candidates": [],
            },
            task_id=task_id,
        )
        return

    print(
        f"[NicheDiscovery] Starting niche discovery for task {task_id} "
        f"| product_type={product_type!r}"
    )

    captured_at = _iso_now()

    # ── Step 1: generate candidates ──────────────────────────────────────────
    try:
        raw_candidates = _generate_candidates(product_type)
    except Exception as exc:
        print(f"[NicheDiscovery] Candidate generation failed: {exc}")
        publish_event(
            event_type="niche.rejected",
            source_agent="niche_discovery_agent",
            payload={
                "task_id":          task_id,
                "product_type":     product_type,
                "reason":           "candidate_generation_failed",
                "error":            str(exc),
                "attempt_results":  [],
                "thresholds_tried": [],
                "all_scored_candidates": [],
            },
            task_id=task_id,
        )
        return

    print(f"[NicheDiscovery] Generated {len(raw_candidates)} candidates")

    # ── Step 1b: filter out niches on failure-history cooldown ────────────────
    raw_candidates, all_blocked = _filter_by_failure_history(raw_candidates, product_type)
    if all_blocked:
        print(
            "[NicheDiscovery] all candidates blocked by failure history within "
            f"cooldown window ({NICHE_FAILURE_COOLDOWN_DAYS} days). Stopping cleanly."
        )
        publish_event(
            event_type="niche.rejected",
            source_agent="niche_discovery_agent",
            payload={
                "task_id":          task_id,
                "product_type":     product_type,
                "reason":           "no_viable_niche_found",
                "blocked_by_failure_history": True,
                "cooldown_days":    NICHE_FAILURE_COOLDOWN_DAYS,
                "attempt_results":  [],
                "thresholds_tried": [
                    NICHE_BASE_OPP_THRESHOLD,
                    NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET,
                    NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET,
                ],
                "all_scored_candidates": [],
            },
            task_id=task_id,
        )
        return
    print(
        f"[NicheDiscovery] {len(raw_candidates)} candidates remain after "
        f"failure-history cooldown filter"
    )

    # ── Step 2: sort + trim to NICHE_MAX_TO_SCORE ────────────────────────────
    sorted_candidates = sorted(
        raw_candidates,
        key=lambda c: c.get("prelim_score", 0),
        reverse=True,
    )
    to_score = sorted_candidates[:NICHE_MAX_TO_SCORE]
    print(
        f"[NicheDiscovery] Scoring top {len(to_score)} of {len(raw_candidates)} "
        f"candidates by prelim_score"
    )

    # ── Step 3: score each candidate ─────────────────────────────────────────
    scored_candidates = []
    for i, candidate in enumerate(to_score):
        print(
            f"[NicheDiscovery] Scoring [{i+1}/{len(to_score)}]: "
            f"'{candidate['query']}' (prelim={candidate.get('prelim_score')})"
        )
        scored = _score_candidate(candidate, product_type, task_id)
        if scored is not None:
            scored_candidates.append(scored)
        if i < len(to_score) - 1:
            time.sleep(NICHE_SCORE_DELAY)

    if not scored_candidates:
        print(f"[NicheDiscovery] No candidates scored successfully for task {task_id}")
        publish_event(
            event_type="niche.rejected",
            source_agent="niche_discovery_agent",
            payload={
                "task_id":          task_id,
                "product_type":     product_type,
                "reason":           "no_candidates_scored",
                "attempt_results":  [],
                "thresholds_tried": [
                    NICHE_BASE_OPP_THRESHOLD,
                    NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET,
                    NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET,
                ],
                "all_scored_candidates": [],
            },
            task_id=task_id,
        )
        return

    # ── Step 4: threshold ladder ──────────────────────────────────────────────
    selected, winning_attempt, winning_threshold, attempt_results = (
        _run_threshold_ladder(scored_candidates)
    )

    # ── Step 5: persist all scored candidates ────────────────────────────────
    selected_query = selected["query"] if selected else None
    db = SessionLocal()
    try:
        _persist_candidates(
            db=db,
            task_id=task_id,
            product_type=product_type,
            scored_candidates=scored_candidates,
            selected_query=selected_query,
            captured_at=captured_at,
        )
        db.commit()

        # Record failure history when no candidate cleared any threshold tier so
        # future runs can skip these niches during the cooldown window. Committed
        # separately so an IntegrityError rollback on a duplicate cannot undo the
        # demand-signal rows persisted above.
        if selected is None:
            _record_candidate_failures(db, product_type, scored_candidates)
            db.commit()
    finally:
        db.close()

    # Strip the ms object from the serialisable payload (not JSON-serialisable)
    serialisable_candidates = [
        {k: v for k, v in c.items() if k != "ms"}
        for c in scored_candidates
    ]

    thresholds_tried = [
        NICHE_BASE_OPP_THRESHOLD,
        NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT2_OFFSET,
        NICHE_BASE_OPP_THRESHOLD - NICHE_ATTEMPT3_OFFSET,
    ]

    # ── Step 6a: emit niche.selected ─────────────────────────────────────────
    if selected:
        selected_serialisable = {k: v for k, v in selected.items() if k != "ms"}
        print(
            f"[NicheDiscovery] SELECTED niche for task {task_id}: "
            f"'{selected['niche_name']}' | query='{selected['query']}' "
            f"| opp={selected['opportunity_score']:.1f} "
            f"| attempt={winning_attempt} threshold={winning_threshold}"
        )
        publish_event(
            event_type="niche.selected",
            source_agent="niche_discovery_agent",
            payload={
                "task_id":            task_id,
                "product_type":       product_type,
                "selected_niche":     selected["niche_name"],
                "selected_query":     selected["query"],
                "selected_angle":     selected.get("angle", ""),
                "selected_buyer_intent": selected.get("buyer_intent", ""),
                "opportunity_score":  selected["opportunity_score"],
                "competition_score":  selected["competition_score"],
                "confidence_score":   selected["confidence_score"],
                "rank_proxy_value":   selected["rank_proxy_value"],
                "rank_proxy_label":   selected["rank_proxy_label"],
                "selection_attempt":  winning_attempt,
                "threshold_used":     winning_threshold,
                "attempt_results":    attempt_results,
                "thresholds_tried":   thresholds_tried,
                "all_scored_candidates": serialisable_candidates,
            },
            task_id=task_id,
        )
        return

    # ── Step 6b: emit niche.rejected ─────────────────────────────────────────
    print(
        f"[NicheDiscovery] REJECTED all candidates for task {task_id} — "
        f"no niche cleared any threshold tier. Stopping cleanly."
    )
    publish_event(
        event_type="niche.rejected",
        source_agent="niche_discovery_agent",
        payload={
            "task_id":          task_id,
            "product_type":     product_type,
            "reason":           "no_viable_niche_found",
            "attempt_results":  attempt_results,
            "thresholds_tried": thresholds_tried,
            "all_scored_candidates": serialisable_candidates,
        },
        task_id=task_id,
    )
