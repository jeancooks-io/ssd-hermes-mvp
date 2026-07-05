"""agents/demand_agent.py
========================
Hermes Demand-Validation Agent

Role
----
Sits between research.completed and design.completed.
Captures real marketplace signals, scores them, persists the result, and emits:

  demand.validated  (outcome=approved_for_design)  → pipeline continues
  demand.rejected   (outcome=rejected_*)            → pipeline stops

Signal architecture (three-layer, marketplace-first)
----------------------------------------------------
Layer 1: Etsy index probe (always runs, no API key needed)
    - Bing RSS site:etsy.com + Bing autocomplete
    - Etsy presence in Bing index, market page existence, autocomplete breadth
    - Price hints from snippets, bestseller snippet mentions
    - Labeled: "bing_rss_etsy_index"

Layer 2: Google Trends probe (always runs, no API key needed)
    - Unofficial widget API: interest over time, trend direction
    - Labeled: "google_trends_unofficial"

Layer 3: Perplexity Sonar (runs when OPENROUTER_API_KEY is set)
    - Live Etsy search observations: result count, price range, bestsellers,
      review counts, ratings, competing shops
    - Labeled: "perplexity_sonar_etsy_search"
    - The synthesis LLM reasons strictly from the observed evidence summary.

Scoring flow
------------
1. Capture real marketplace signals (both layers)
2. Compute scores directly from observed data where possible
3. Call synthesis LLM with the observed evidence injected into the prompt
   (LLM receives facts, not blank context → produces better-grounded rationale)
4. Scores from real data override / anchor LLM scores:
   - opportunity_score: real data → normalized, else LLM estimate
   - competition_score: real data → calibrated from result count/competition signals
   - confidence_score: real data → boosted, else LLM estimate
5. Persist DemandSignal + DemandRankSnapshot using real rank proxy where available

Observed vs inferred separation
---------------------------------
- demand_signals.raw_metadata_json stores the full observed marketplace data
  struct separately from the LLM scoring output
- rank_proxy_label documents exactly what rank_proxy was derived from

Decision thresholds (configurable via env vars)
-----------------------------------------------
DEMAND_MIN_OPPORTUNITY   default 55   approve when opportunity_score >= this
DEMAND_MAX_COMPETITION   default 65   approve when competition_score <= this
DEMAND_MIN_CONFIDENCE    default 40   approve when confidence_score >= this

Retention / pruning
-------------------
After inserting a new snapshot, prune_weak_snapshots() drops old weak-rank
snapshots while preserving the most-recent and best-ranked anchors.
"""

import json
import os
import requests
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv

from bus import publish_event
from db import SessionLocal
from models import DemandSignal, DemandRankSnapshot
from services.marketplace_signals import (
    capture_marketplace_signals,
    build_evidence_summary,
    MarketplaceSignals,
    TrendSignals,
)

load_dotenv()

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4.1-mini")

# ── Thresholds (override via .env) ───────────────────────────────────────────
DEMAND_MIN_OPPORTUNITY = float(os.getenv("DEMAND_MIN_OPPORTUNITY", "55"))
DEMAND_MAX_COMPETITION = float(os.getenv("DEMAND_MAX_COMPETITION", "65"))
DEMAND_MIN_CONFIDENCE  = float(os.getenv("DEMAND_MIN_CONFIDENCE",  "40"))

# Retention
DEMAND_RETENTION_DAYS      = int(os.getenv("DEMAND_RETENTION_DAYS", "30"))
DEMAND_WEAK_RANK_THRESHOLD = float(os.getenv("DEMAND_WEAK_RANK_THRESHOLD", "40"))

# ── Schema for synthesis LLM ─────────────────────────────────────────────────
# The synthesis LLM receives real observed evidence and returns calibrated scores
# + rationale. It is NOT the primary source of truth for demand; real data is.
SYNTHESIS_SCHEMA = {
    "name": "demand_synthesis",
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


# ── Synthesis LLM call (grounded by real evidence) ──────────────────────────

def _call_synthesis_scorer(
    research_payload: dict,
    evidence_summary: str,
    ms: MarketplaceSignals,
) -> dict:
    """Call the synthesis LLM with observed marketplace evidence injected.

    The LLM's role here is:
    - Interpret the observed evidence in context of the research
    - Fill in scores that real data cannot determine (e.g. seasonality risk)
    - Produce the human-readable rationale

    Real-data scores will OVERRIDE the LLM scores after this call returns,
    so the LLM is used for synthesis and gap-filling, not as the primary source.
    """
    product_type = research_payload.get("product_type", "")
    audience     = research_payload.get("audience", "")
    top_keywords = research_payload.get("top_keywords", [])
    primary_keyword = top_keywords[0] if top_keywords else product_type
    recommended  = research_payload.get("recommended_option", {})

    prompt = f"""You are a demand-validation analyst for a print-on-demand Etsy store.

You have been given REAL OBSERVED marketplace data from live searches across
three layers (Etsy index, Google Trends, Perplexity Sonar). Reason STRICTLY
from this observed evidence. Do NOT invent numbers, do NOT fall back to
training-data estimates for anything the evidence already reports. Where the
evidence is silent, say so in the rationale and score conservatively rather
than guessing.

--- OBSERVED MARKETPLACE EVIDENCE ---
{evidence_summary}
--- END EVIDENCE ---

Research context (for framing only — NOT a source of demand numbers):
- product_type: {product_type}
- primary_keyword: {primary_keyword}
- audience: {audience}
- all_keywords: {json.dumps(top_keywords)}
- recommended_concept: {recommended.get('name', '')}
- concept_reason: {recommended.get('reason', '')}

Scoring instructions (evidence-only):
1. opportunity_score (0-100): Derive from the observed rank proxy, Etsy result
   count, Google Trends interest, and bestseller/demand signals actually present
   in the evidence. If the evidence shows no real signals, score conservatively.
   80-100 = very high (proven bestseller territory)
   60-79  = solid demand
   40-59  = moderate (worth testing)
   0-39   = weak (avoid)

2. competition_score (0-100): Derive from observed result count, competitor
   domains, and saturation signals in the evidence. Higher = more competitive.

3. confidence_score (0-100): Reflect the quality/breadth of the observed
   evidence only. High when Sonar reports high/medium confidence with a result
   count; medium when only Etsy-index or Trends data is present; low when the
   evidence reports no real signals.

4. bestseller_flag: 1 only if bestseller badges/mentions appear in the evidence.
5. price_estimate: Use the observed median price if present; otherwise -1.
6. review_count_estimate: Use observed avg_review_count if present; otherwise -1.
7. rating_estimate: Use observed avg_rating if present; otherwise -1.
8. risk_flags: Draw from observed competition/saturation signals in the evidence.
9. rationale: 2-3 sentences citing the specific observed evidence you relied on.
10. keyword: Copy primary_keyword exactly.
11. niche: Describe the niche/audience in 3-7 words.
12. marketplace: Return "etsy".

Be honest and calibrated. Every score must trace back to the observed evidence.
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
                    "content": (
                        "You synthesize observed marketplace evidence into structured demand scores. "
                        "Anchor scores to provided observed data. Never fabricate evidence."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": SYNTHESIS_SCHEMA,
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


def _override_scores_with_real_data(scores: dict, ms: MarketplaceSignals) -> dict:
    """Override or anchor LLM scores using real observed data where available.

    This ensures real marketplace evidence drives the final scores, not just
    LLM interpretation.

    Override logic:
    - rank_proxy_value → opportunity_score (if real signal available)
    - sonar result count → competition_score calibration
    - sonar price data → price_estimate
    - sonar review/rating → review_count_estimate / rating_estimate
    - sonar bestseller count → bestseller_flag
    - sonar confidence → confidence_score floor
    """
    updated = dict(scores)

    sonar  = ms.sonar
    trends = ms.trends
    bing   = ms.etsy_index  # Layer 1 (a.k.a. ms.bing)

    # ── opportunity_score + competition_score: only anchor to rank_proxy when ─
    # it reflects REAL observed evidence. A degraded rank_proxy (the 15.0
    # weak-signal constant or the None no-signal case) means "no reliable
    # evidence", NOT "weak demand" — blending it in would drag opportunity below
    # the approval gate and silently reject every query. In that case we fall
    # back to the LLM opportunity/competition judgement instead.
    if ms.rank_proxy_is_real:
        # Blend: weight real signal 70%, LLM 30% (trust but don't hard-override)
        llm_opp = float(scores.get("opportunity_score", 50))
        updated["opportunity_score"] = round(
            0.7 * ms.rank_proxy_value + 0.3 * llm_opp, 1
        )

        # competition_score: anchor by layer priority (sonar > etsy_index)
        if sonar and sonar.fetch_ok and sonar.etsy_result_count > 0:
            import math
            count = sonar.etsy_result_count
            # >500k results = very high competition (90+); 100k = high (70);
            # 10k = moderate (50); 1k = low-moderate (35); <500 = low (20)
            comp_from_count = min(90.0, (math.log10(max(1, count)) / 6.0) * 90)
            llm_comp = float(scores.get("competition_score", 50))
            updated["competition_score"] = round(
                0.7 * comp_from_count + 0.3 * llm_comp, 1
            )
        elif bing and bing.fetch_ok and bing.non_etsy_competitor_count > 0:
            # No sonar count: use observed competing (non-Etsy) domains as a mild
            # saturation proxy. Capped so it never dominates the LLM estimate.
            comp_from_domains = min(60.0, bing.non_etsy_competitor_count * 12.0)
            llm_comp = float(scores.get("competition_score", 50))
            updated["competition_score"] = round(
                0.5 * comp_from_domains + 0.5 * llm_comp, 1
            )

    # ── confidence_score: boost by layer priority (sonar > trends > etsy) ─────
    if sonar and sonar.fetch_ok:
        conf_boost = {
            "high": 20,
            "medium": 10,
            "low": 0,
        }.get(sonar.model_data_confidence, 0)
        if sonar.etsy_result_count > 0:
            conf_boost += 10  # direct result count available
        updated["confidence_score"] = min(
            95.0, float(scores.get("confidence_score", 50)) + conf_boost
        )
    elif trends and trends.fetch_ok and trends.avg_interest_3m > 0:
        # Trends-only data: moderate confidence boost.
        updated["confidence_score"] = min(
            85.0, float(scores.get("confidence_score", 40)) + 12
        )
    elif bing and bing.fetch_ok and bing.etsy_items_count > 0:
        # Etsy-index-only data: smaller confidence boost.
        updated["confidence_score"] = min(
            80.0, float(scores.get("confidence_score", 40)) + 10
        )

    # ── price_estimate: use observed median if available ──────────────────────
    if sonar and sonar.fetch_ok and sonar.price_median >= 0:
        updated["price_estimate"] = sonar.price_median
    elif bing and bing.price_median is not None:
        updated["price_estimate"] = bing.price_median

    # ── review_count_estimate ─────────────────────────────────────────────────
    if sonar and sonar.fetch_ok and sonar.avg_review_count >= 0:
        updated["review_count_estimate"] = sonar.avg_review_count

    # ── rating_estimate ───────────────────────────────────────────────────────
    if sonar and sonar.fetch_ok and sonar.avg_rating >= 0:
        updated["rating_estimate"] = sonar.avg_rating

    # ── bestseller_flag: use observed count ──────────────────────────────────
    if sonar and sonar.fetch_ok and sonar.bestseller_count >= 0:
        updated["bestseller_flag"] = 1 if sonar.bestseller_count > 0 else 0
    elif bing and bing.bestseller_snippet_mentions > 0:
        updated["bestseller_flag"] = 1

    return updated


# ── Decision logic ────────────────────────────────────────────────────────────

def _determine_outcome(scores: dict) -> str:
    """Map final (real-data-anchored) scores to a validation outcome."""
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


# ── Trend direction ───────────────────────────────────────────────────────────

def _trend_direction(snapshots: list) -> str:
    """Compute trend from DemandRankSnapshot objects (oldest first).

    Uses rank_proxy (higher = better). Compares first vs last.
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


# ── Persistence ───────────────────────────────────────────────────────────────

def _insert_demand_signal(
    db, task_id, keyword, product_type, niche,
    marketplace, scores, outcome, rationale,
    risk_flags, raw_metadata, captured_at,
) -> int:
    """Insert a DemandSignal row and return its id.

    raw_metadata contains both observed marketplace facts and LLM synthesis output
    for full auditability.
    """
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
        raw_metadata_json=json.dumps(raw_metadata),
        captured_at=captured_at,
    )
    db.add(record)
    db.flush()
    return record.id


def _insert_rank_snapshot(
    db, keyword, product_type, niche, marketplace,
    scores, ms: MarketplaceSignals, signal_id, captured_at,
) -> None:
    """Insert a DemandRankSnapshot with real rank_proxy where available."""
    # Use real rank proxy if available; fall back to opportunity_score
    rp_value = ms.rank_proxy_value if ms.rank_proxy_value is not None else scores.get("opportunity_score")
    rp_label = ms.rank_proxy_label

    # Observed price/review/rating: prefer sonar, then Bing, then LLM estimate
    sonar = ms.sonar
    bing  = ms.bing

    price = None
    review_count = None
    rating = None

    if sonar and sonar.fetch_ok:
        price        = sonar.price_median if sonar.price_median >= 0 else None
        review_count = sonar.avg_review_count if sonar.avg_review_count >= 0 else None
        rating       = sonar.avg_rating if sonar.avg_rating >= 0 else None

    if price is None and bing and bing.price_median is not None:
        price = bing.price_median

    if price is None:
        price = scores.get("price_estimate")
    if review_count is None:
        review_count = scores.get("review_count_estimate")
    if rating is None:
        rating = scores.get("rating_estimate")

    bestseller = int(scores.get("bestseller_flag", 0))

    snap = DemandRankSnapshot(
        keyword=keyword,
        product_type=product_type,
        niche=niche,
        marketplace=marketplace,
        rank_proxy=rp_value,
        rank_proxy_label=rp_label,
        bestseller_flag=bestseller,
        price=price,
        review_count=review_count,
        rating=rating,
        demand_signal_id=signal_id,
        captured_at=captured_at,
    )
    db.add(snap)


def prune_weak_snapshots(
    db, keyword: str, product_type: str, niche: str, marketplace: str
) -> int:
    """Remove old weak-rank snapshots, preserving anchors.

    Retention rules (priority order):
    1. Keep ALL snapshots newer than DEMAND_RETENTION_DAYS days.
    2. Always keep the most-recent snapshot.
    3. Always keep the best-ranked (highest rank_proxy) snapshot.
    4. Delete old snapshots where rank_proxy < DEMAND_WEAK_RANK_THRESHOLD.

    Returns the count of deleted rows.
    """
    cutoff_date = datetime.now(timezone.utc) - timedelta(days=DEMAND_RETENTION_DAYS)
    cutoff_iso  = cutoff_date.isoformat()

    snaps = (
        db.query(DemandRankSnapshot)
        .filter(
            DemandRankSnapshot.keyword      == keyword,
            DemandRankSnapshot.product_type == product_type,
            DemandRankSnapshot.niche        == niche,
            DemandRankSnapshot.marketplace  == marketplace,
        )
        .order_by(DemandRankSnapshot.captured_at.asc())
        .all()
    )

    if not snaps:
        return 0

    keep_ids = set()
    keep_ids.add(snaps[-1].id)                                        # most recent
    best = max(snaps, key=lambda s: (s.rank_proxy or 0.0))
    keep_ids.add(best.id)                                             # best-ranked

    deleted = 0
    for snap in snaps:
        if snap.id in keep_ids:
            continue
        if snap.captured_at >= cutoff_iso:                            # recent enough
            continue
        if (snap.rank_proxy or 0.0) < DEMAND_WEAK_RANK_THRESHOLD:    # weak rank
            db.delete(snap)
            deleted += 1

    return deleted


def get_prior_snapshots(
    db, keyword: str, product_type: str, niche: str, marketplace: str
) -> list:
    """Return all existing rank snapshots for this key, oldest first."""
    return (
        db.query(DemandRankSnapshot)
        .filter(
            DemandRankSnapshot.keyword      == keyword,
            DemandRankSnapshot.product_type == product_type,
            DemandRankSnapshot.niche        == niche,
            DemandRankSnapshot.marketplace  == marketplace,
        )
        .order_by(DemandRankSnapshot.captured_at.asc())
        .all()
    )


# ── Main entry point ──────────────────────────────────────────────────────────

def handle_demand_validation(event) -> None:
    """Main entry point called by the orchestrator on research.completed.

    Flow:
    1. Parse research payload
    2. Capture real marketplace signals (Bing RSS + Sonar if key available)
    3. Call synthesis LLM with observed evidence injected
    4. Override LLM scores with real data anchors
    5. Determine outcome
    6. Persist DemandSignal + DemandRankSnapshot
    7. Prune weak old snapshots
    8. Emit demand.validated or demand.rejected
    """
    research_payload = (
        json.loads(event.payload)
        if isinstance(event.payload, str)
        else event.payload
    )

    product_type    = research_payload.get("product_type", "")
    top_keywords    = research_payload.get("top_keywords", [])
    primary_keyword = top_keywords[0] if top_keywords else product_type
    audience        = research_payload.get("audience", "")

    captured_at = _iso_now()

    print(
        f"[DemandAgent] Starting demand validation for task {event.task_id} "
        f"| keyword={primary_keyword!r} product_type={product_type!r}"
    )

    # ── Step 1: Capture real marketplace signals ──────────────────────────────
    ms = capture_marketplace_signals(primary_keyword, product_type, audience)

    if ms.has_real_signals:
        print(
            f"[DemandAgent] Real signals captured: "
            f"bing_etsy={ms.bing.etsy_items_count if ms.bing else 0} "
            f"sonar_ok={ms.sonar.fetch_ok if ms.sonar else False} "
            f"rank_proxy={ms.rank_proxy_value} ({ms.rank_proxy_label})"
        )
    else:
        print(
            f"[DemandAgent] No real signals captured — falling back to LLM-only scoring. "
            f"bing_error={ms.bing.fetch_error if ms.bing else 'N/A'}"
        )

    # ── Step 2: Build evidence summary for synthesis LLM ─────────────────────
    evidence_summary = build_evidence_summary(ms)

    # ── Step 3: Synthesis LLM call (evidence-grounded) ───────────────────────
    llm_scores = _call_synthesis_scorer(research_payload, evidence_summary, ms)

    keyword    = llm_scores.get("keyword") or primary_keyword
    niche      = llm_scores.get("niche")   or audience
    marketplace = llm_scores.get("marketplace", "etsy")
    risk_flags = llm_scores.get("risk_flags", [])
    rationale  = llm_scores.get("rationale", "")

    # ── Step 4: Override/anchor LLM scores with real data ────────────────────
    final_scores = _override_scores_with_real_data(llm_scores, ms)

    # ── Step 5: Determine outcome ─────────────────────────────────────────────
    outcome = _determine_outcome(final_scores)

    # ── Step 6: Persist ───────────────────────────────────────────────────────
    # raw_metadata stores both observed facts and synthesis output for full audit
    raw_metadata = {
        "observed": ms.to_dict(),
        "llm_synthesis": llm_scores,
        "final_scores": final_scores,
    }

    db = SessionLocal()
    try:
        prior_snaps = get_prior_snapshots(db, keyword, product_type, niche, marketplace)
        trend = _trend_direction(prior_snaps)

        signal_id = _insert_demand_signal(
            db=db,
            task_id=event.task_id,
            keyword=keyword,
            product_type=product_type,
            niche=niche,
            marketplace=marketplace,
            scores=final_scores,
            outcome=outcome,
            rationale=rationale,
            risk_flags=risk_flags,
            raw_metadata=raw_metadata,
            captured_at=captured_at,
        )

        _insert_rank_snapshot(
            db=db,
            keyword=keyword,
            product_type=product_type,
            niche=niche,
            marketplace=marketplace,
            scores=final_scores,
            ms=ms,
            signal_id=signal_id,
            captured_at=captured_at,
        )

        db.commit()

        pruned = prune_weak_snapshots(db, keyword, product_type, niche, marketplace)
        if pruned:
            db.commit()
            print(
                f"[DemandAgent] Pruned {pruned} weak snapshot(s) "
                f"for key={keyword!r}/{product_type!r}"
            )

    finally:
        db.close()

    # ── Step 7: Emit outcome event ────────────────────────────────────────────
    event_payload = {
        "task_id": event.task_id,
        "keyword": keyword,
        "product_type": product_type,
        "niche": niche,
        "marketplace": marketplace,
        "opportunity_score": final_scores.get("opportunity_score"),
        "competition_score": final_scores.get("competition_score"),
        "confidence_score": final_scores.get("confidence_score"),
        "bestseller_flag": final_scores.get("bestseller_flag"),
        "price": final_scores.get("price_estimate"),
        "review_count": final_scores.get("review_count_estimate"),
        "rating": final_scores.get("rating_estimate"),
        "risk_flags": risk_flags,
        "rationale": rationale,
        "trend": trend,
        "outcome": outcome,
        # Signal provenance for downstream inspection
        "has_real_signals": ms.has_real_signals,
        "rank_proxy_label": ms.rank_proxy_label,
        "rank_proxy_value": ms.rank_proxy_value,
        # Pass research payload through so design agent has full context
        "research_payload": research_payload,
    }

    if outcome == "approved_for_design":
        print(
            f"[DemandAgent] APPROVED task {event.task_id} | "
            f"opp={final_scores.get('opportunity_score')} "
            f"comp={final_scores.get('competition_score')} "
            f"conf={final_scores.get('confidence_score')} "
            f"real_signals={ms.has_real_signals} trend={trend}"
        )
        publish_event(
            event_type="demand.validated",
            source_agent="demand_agent",
            payload=event_payload,
            task_id=event.task_id,
        )
    else:
        print(
            f"[DemandAgent] REJECTED task {event.task_id} | "
            f"outcome={outcome} real_signals={ms.has_real_signals} | {rationale}"
        )
        publish_event(
            event_type="demand.rejected",
            source_agent="demand_agent",
            payload=event_payload,
            task_id=event.task_id,
        )


# ── Backward-compat alias (tests written against the original API) ──────────────────
# The synthesis scorer was renamed from _call_demand_scorer when real-signal
# injection was added in Task 2.  Patching the old name still works because
# handle_demand_validation references _call_synthesis_scorer; patches on
# this alias don't intercept the real call.  The alias exists only so that
# tests which import the old name don't get an AttributeError on module load.
_call_demand_scorer = _call_synthesis_scorer
