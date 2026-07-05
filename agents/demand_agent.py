"""agents/demand_agent.py
========================
Hermes Demand-Validation Agent

Role
----
Sits between research.completed and design.completed.
Consumes a research payload, evaluates demand signals via LLM scoring,
persists the scored signal + a rank snapshot, and emits either:

  demand.validated  (outcome=approved_for_design)  → pipeline continues
  demand.rejected   (outcome=rejected_*)            → pipeline stops

Signal model
------------
The agent extracts the following fields from the research payload and
enriches them via an LLM demand-scoring call:

  keyword            top keyword from research
  product_type       from research
  niche / audience   from research
  marketplace        "etsy" (labelled; can be extended)
  opportunity_score  0-100  (higher = more opportunity)
  competition_score  0-100  (lower = less competitive)
  confidence_score   0-100  (data quality)
  bestseller_flag    1 if LLM infers bestseller-level demand
  price              price estimate
  review_count       estimated review count
  rating             estimated rating
  rank_proxy         opportunity_score used as rank proxy (labelled)
  risk_flags         list of risk strings

Decision thresholds (configurable via env vars)
-----------------------------------------------
DEMAND_MIN_OPPORTUNITY   default 55   approve when opportunity_score >= this
DEMAND_MAX_COMPETITION   default 65   approve when competition_score <= this
DEMAND_MIN_CONFIDENCE    default 40   approve when confidence_score >= this

Retention / pruning
-------------------
After inserting a new snapshot, prune_weak_snapshots() is called.
It removes old (>DEMAND_RETENTION_DAYS days) weak-rank snapshots for
the same key, preserving:
  - the most recent snapshot always
  - the best-ranked (lowest rank_proxy) snapshot always
  - any snapshot newer than DEMAND_RETENTION_DAYS days
This ensures trend analysis always has at least two anchor points.
"""

import json
import os
import requests
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

from bus import publish_event
from db import SessionLocal
from models import DemandSignal, DemandRankSnapshot

load_dotenv()

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4.1-mini")

# ── Thresholds (override via .env) ───────────────────────────────────────────
DEMAND_MIN_OPPORTUNITY = float(os.getenv("DEMAND_MIN_OPPORTUNITY", "55"))
DEMAND_MAX_COMPETITION = float(os.getenv("DEMAND_MAX_COMPETITION", "65"))
DEMAND_MIN_CONFIDENCE  = float(os.getenv("DEMAND_MIN_CONFIDENCE",  "40"))

# Retention: drop weak snapshots older than this many days
DEMAND_RETENTION_DAYS  = int(os.getenv("DEMAND_RETENTION_DAYS", "30"))

# rank_proxy floor: snapshots with rank_proxy >= this are considered weak
# (rank_proxy = opportunity_score; higher = better, so weak means LOW score)
DEMAND_WEAK_RANK_THRESHOLD = float(os.getenv("DEMAND_WEAK_RANK_THRESHOLD", "40"))

DEMAND_SCORING_SCHEMA = {
    "name": "demand_score",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "keyword": {"type": "string"},
            "niche": {"type": "string"},
            "marketplace": {"type": "string"},
            "opportunity_score": {"type": "number"},
            "competition_score": {"type": "number"},
            "confidence_score": {"type": "number"},
            "bestseller_flag": {"type": "integer"},
            "price_estimate": {"type": "number"},
            "review_count_estimate": {"type": "integer"},
            "rating_estimate": {"type": "number"},
            "risk_flags": {
                "type": "array",
                "items": {"type": "string"}
            },
            "rationale": {"type": "string"}
        },
        "required": [
            "keyword", "niche", "marketplace",
            "opportunity_score", "competition_score", "confidence_score",
            "bestseller_flag", "price_estimate", "review_count_estimate",
            "rating_estimate", "risk_flags", "rationale"
        ],
        "additionalProperties": False
    }
}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _call_demand_scorer(research_payload: dict) -> dict:
    """Ask the LLM to score demand signals for this research payload.

    Returns the parsed JSON scoring dict, or raises on API failure.
    """
    product_type = research_payload.get("product_type", "")
    audience = research_payload.get("audience", "")
    top_keywords = research_payload.get("top_keywords", [])
    primary_keyword = top_keywords[0] if top_keywords else product_type
    recommended = research_payload.get("recommended_option", {})
    recommended_name = recommended.get("name", "")
    recommended_reason = recommended.get("reason", "")

    prompt = f"""
You are a demand-validation analyst for a print-on-demand Etsy store.

You will evaluate the commercial viability of the following product opportunity
and return a structured demand score.

Inputs:
- product_type: {product_type}
- primary_keyword: {primary_keyword}
- audience: {audience}
- all_keywords: {json.dumps(top_keywords)}
- recommended_concept: {recommended_name}
- concept_reason: {recommended_reason}

Scoring rules:
1. opportunity_score: 0-100. How strong is buyer demand for this keyword/niche on Etsy?
   Use your knowledge of Etsy search behavior, seasonal trends, and niche popularity.
   80-100 = very high demand (proven bestseller territory)
   60-79  = solid demand (good opportunity)
   40-59  = moderate demand (worth testing)
   0-39   = weak demand (avoid)

2. competition_score: 0-100. How saturated is this niche on Etsy?
   Higher = more competitive (harder to rank).
   0-30   = low competition (easy entry)
   31-60  = moderate competition (manageable)
   61-80  = high competition (difficult)
   81-100 = extreme saturation (avoid unless strong differentiation)

3. confidence_score: 0-100. How confident are you in these estimates?
   Based on how specific and actionable the keyword/audience is.
   High confidence = very specific niche with clear buyer intent.
   Low confidence = vague or generic query.

4. bestseller_flag: 1 if this keyword/niche typically has Etsy bestsellers with
   high review counts (500+), 0 otherwise.

5. price_estimate: Typical selling price in USD for this product type in this niche.

6. review_count_estimate: Estimated average review count for top listings in this niche.

7. rating_estimate: Estimated average rating (1.0-5.0) for top listings.

8. risk_flags: List any risk strings. Examples:
   "high_competition", "seasonal_only", "low_margin", "oversaturated",
   "trend_fading", "generic_keyword", "unclear_audience".

9. rationale: 1-2 sentence explanation of the overall opportunity assessment.

10. keyword: Copy primary_keyword exactly.
11. niche: Describe the niche/audience in 3-7 words.
12. marketplace: Return "etsy".

Be calibrated and honest. Avoid over-optimism.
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
                {"role": "system", "content": "You return only structured demand scoring results."},
                {"role": "user", "content": prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": DEMAND_SCORING_SCHEMA,
            },
        },
        timeout=60,
    )
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    if isinstance(content, str):
        return json.loads(content)
    return content


def _determine_outcome(scores: dict) -> str:
    """Map scores to a validation outcome string."""
    opp  = float(scores.get("opportunity_score", 0))
    comp = float(scores.get("competition_score", 100))
    conf = float(scores.get("confidence_score", 0))

    if conf < DEMAND_MIN_CONFIDENCE:
        return "rejected_insufficient_confidence"
    if opp < DEMAND_MIN_OPPORTUNITY:
        return "rejected_low_demand"
    if comp > DEMAND_MAX_COMPETITION:
        return "rejected_high_competition"
    return "approved_for_design"


def _trend_direction(snapshots: list) -> str:
    """Compute trend from a list of DemandRankSnapshot objects (oldest first).

    Uses rank_proxy (= opportunity_score). Higher is better.
    Rising   = latest significantly higher than earliest
    Declining= latest significantly lower than earliest
    Stable   = within noise band
    insufficient_history = fewer than 2 snapshots
    """
    if len(snapshots) < 2:
        return "insufficient_history"

    first = snapshots[0].rank_proxy or 0.0
    last  = snapshots[-1].rank_proxy or 0.0
    delta = last - first

    if delta >= 5:
        return "rising"
    if delta <= -5:
        return "declining"
    return "stable"


def _insert_demand_signal(db, task_id, keyword, product_type, niche,
                           marketplace, scores, outcome, rationale,
                           risk_flags, raw_scores, captured_at) -> int:
    """Insert a DemandSignal row and return its id."""
    record = DemandSignal(
        task_id=task_id,
        keyword=keyword,
        product_type=product_type,
        niche=niche,
        marketplace=marketplace,
        opportunity_score=scores.get("opportunity_score"),
        competition_score=scores.get("competition_score"),
        confidence_score=scores.get("confidence_score"),
        outcome=outcome,
        rationale=rationale,
        risk_flags_json=json.dumps(risk_flags),
        raw_metadata_json=json.dumps(raw_scores),
        captured_at=captured_at,
    )
    db.add(record)
    db.flush()  # get id before commit
    return record.id


def _insert_rank_snapshot(db, keyword, product_type, niche, marketplace,
                           scores, signal_id, captured_at) -> None:
    """Insert a DemandRankSnapshot row."""
    snap = DemandRankSnapshot(
        keyword=keyword,
        product_type=product_type,
        niche=niche,
        marketplace=marketplace,
        # rank_proxy = opportunity_score (higher = better demand rank)
        rank_proxy=scores.get("opportunity_score"),
        rank_proxy_label="llm_opportunity_score_0_100",
        bestseller_flag=int(scores.get("bestseller_flag", 0)),
        price=scores.get("price_estimate"),
        review_count=scores.get("review_count_estimate"),
        rating=scores.get("rating_estimate"),
        demand_signal_id=signal_id,
        captured_at=captured_at,
    )
    db.add(snap)


def prune_weak_snapshots(db, keyword: str, product_type: str,
                          niche: str, marketplace: str) -> int:
    """Remove old weak-rank snapshots, preserving anchors.

    Retention rules (applied in this order):
    1. Keep ALL snapshots newer than DEMAND_RETENTION_DAYS days.
    2. Keep the single most-recent snapshot regardless of age or rank.
    3. Keep the single best-ranked (highest rank_proxy) snapshot regardless of age.
    4. Delete remaining old snapshots where rank_proxy < DEMAND_WEAK_RANK_THRESHOLD
       (i.e. low opportunity / weak signal).

    Returns the count of deleted rows.
    """
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=DEMAND_RETENTION_DAYS)
    cutoff_iso  = cutoff_date.isoformat()

    snaps = (
        db.query(DemandRankSnapshot)
        .filter(
            DemandRankSnapshot.keyword == keyword,
            DemandRankSnapshot.product_type == product_type,
            DemandRankSnapshot.niche == niche,
            DemandRankSnapshot.marketplace == marketplace,
        )
        .order_by(DemandRankSnapshot.captured_at.asc())
        .all()
    )

    if not snaps:
        return 0

    # Anchor IDs to always keep
    keep_ids = set()
    keep_ids.add(snaps[-1].id)  # most recent

    best = max(snaps, key=lambda s: (s.rank_proxy or 0.0))
    keep_ids.add(best.id)       # best-ranked

    deleted = 0
    for snap in snaps:
        if snap.id in keep_ids:
            continue
        # keep if recent enough
        if snap.captured_at >= cutoff_iso:
            continue
        # delete only if weak rank
        if (snap.rank_proxy or 0.0) < DEMAND_WEAK_RANK_THRESHOLD:
            db.delete(snap)
            deleted += 1

    return deleted


def get_prior_snapshots(db, keyword: str, product_type: str,
                         niche: str, marketplace: str) -> list:
    """Return all existing rank snapshots for this key, oldest first."""
    return (
        db.query(DemandRankSnapshot)
        .filter(
            DemandRankSnapshot.keyword == keyword,
            DemandRankSnapshot.product_type == product_type,
            DemandRankSnapshot.niche == niche,
            DemandRankSnapshot.marketplace == marketplace,
        )
        .order_by(DemandRankSnapshot.captured_at.asc())
        .all()
    )


def handle_demand_validation(event) -> None:
    """Main entry point called by the orchestrator on research.completed.

    Reads the research payload, calls the LLM demand scorer, persists signal
    + snapshot, prunes weak old snapshots, and emits demand.validated or
    demand.rejected.
    """
    research_payload = (
        json.loads(event.payload)
        if isinstance(event.payload, str)
        else event.payload
    )

    product_type = research_payload.get("product_type", "")
    top_keywords = research_payload.get("top_keywords", [])
    primary_keyword = top_keywords[0] if top_keywords else product_type
    audience = research_payload.get("audience", "")

    captured_at = _iso_now()

    print(f"[DemandAgent] Scoring demand for task {event.task_id} | keyword={primary_keyword!r}")

    # ── LLM scoring ──────────────────────────────────────────────────────────
    scores = _call_demand_scorer(research_payload)

    keyword    = scores.get("keyword") or primary_keyword
    niche      = scores.get("niche")   or audience
    marketplace = scores.get("marketplace", "etsy")
    risk_flags = scores.get("risk_flags", [])
    rationale  = scores.get("rationale", "")

    outcome = _determine_outcome(scores)

    # ── Persist ──────────────────────────────────────────────────────────────
    db = SessionLocal()
    try:
        # Fetch prior snapshots BEFORE inserting the new one (for trend)
        prior_snaps = get_prior_snapshots(db, keyword, product_type, niche, marketplace)
        trend = _trend_direction(prior_snaps)

        signal_id = _insert_demand_signal(
            db=db,
            task_id=event.task_id,
            keyword=keyword,
            product_type=product_type,
            niche=niche,
            marketplace=marketplace,
            scores=scores,
            outcome=outcome,
            rationale=rationale,
            risk_flags=risk_flags,
            raw_scores=scores,
            captured_at=captured_at,
        )

        _insert_rank_snapshot(
            db=db,
            keyword=keyword,
            product_type=product_type,
            niche=niche,
            marketplace=marketplace,
            scores=scores,
            signal_id=signal_id,
            captured_at=captured_at,
        )

        db.commit()

        # Prune weak old snapshots (after commit so anchor row is visible)
        pruned = prune_weak_snapshots(db, keyword, product_type, niche, marketplace)
        if pruned:
            db.commit()
            print(f"[DemandAgent] Pruned {pruned} weak snapshot(s) for key={keyword!r}/{product_type!r}")

    finally:
        db.close()

    # ── Emit outcome event ────────────────────────────────────────────────────
    event_payload = {
        "task_id": event.task_id,
        "keyword": keyword,
        "product_type": product_type,
        "niche": niche,
        "marketplace": marketplace,
        "opportunity_score": scores.get("opportunity_score"),
        "competition_score": scores.get("competition_score"),
        "confidence_score": scores.get("confidence_score"),
        "bestseller_flag": scores.get("bestseller_flag"),
        "price": scores.get("price_estimate"),
        "review_count": scores.get("review_count_estimate"),
        "rating": scores.get("rating_estimate"),
        "risk_flags": risk_flags,
        "rationale": rationale,
        "trend": trend,
        "outcome": outcome,
        # Pass research payload through so design agent still has full context
        "research_payload": research_payload,
    }

    if outcome == "approved_for_design":
        print(
            f"[DemandAgent] APPROVED task {event.task_id} | "
            f"opp={scores.get('opportunity_score')} comp={scores.get('competition_score')} "
            f"conf={scores.get('confidence_score')} trend={trend}"
        )
        publish_event(
            event_type="demand.validated",
            source_agent="demand_agent",
            payload=event_payload,
            task_id=event.task_id,
        )
    else:
        print(
            f"[DemandAgent] REJECTED task {event.task_id} | outcome={outcome} | {rationale}"
        )
        publish_event(
            event_type="demand.rejected",
            source_agent="demand_agent",
            payload=event_payload,
            task_id=event.task_id,
        )
