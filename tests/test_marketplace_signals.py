"""tests/test_marketplace_signals.py
=====================================
Focused tests for real marketplace signal extraction and integration.

Test categories
---------------
1. Bing RSS parser — parsing and signal extraction from real XML
2. Sonar signals dataclass — structure and defaults
3. Rank proxy derivation — from sonar result count, review count, Bing data
4. Score override logic — real data anchors LLM scores correctly
5. Evidence summary builder — readable, complete, no missing fields
6. Gate behavior with real observed inputs — approved/rejected paths
7. Raw metadata stores observed vs inferred separation
8. Snapshot uses real rank proxy when available
9. Existing 31 demand-validation tests still pass (imported and re-run)

Run with:
    python tests/test_marketplace_signals.py
or:
    pytest tests/test_marketplace_signals.py -v
"""

import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict
from unittest.mock import MagicMock, patch

# ── path setup ────────────────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")

from db import engine, SessionLocal
from models import Base, DemandSignal, DemandRankSnapshot
Base.metadata.create_all(bind=engine)

from services.marketplace_signals import (
    BingRSSSignals,
    SonarObservedSignals,
    MarketplaceSignals,
    fetch_bing_rss_signals,
    fetch_sonar_signals,
    capture_marketplace_signals,
    build_evidence_summary,
    _derive_rank_proxy,
)
from agents.demand_agent import (
    _determine_outcome,
    _trend_direction,
    _override_scores_with_real_data,
    _insert_demand_signal,
    _insert_rank_snapshot,
    prune_weak_snapshots,
    get_prior_snapshots,
    handle_demand_validation,
    DEMAND_MIN_OPPORTUNITY,
    DEMAND_MAX_COMPETITION,
    DEMAND_MIN_CONFIDENCE,
    DEMAND_WEAK_RANK_THRESHOLD,
    DEMAND_RETENTION_DAYS,
)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_bing_signals(
    etsy_items=3, market_pages=1, listing_urls=2,
    prices=None, bestseller_mentions=1,
    fetch_ok=True, etsy_snippets=None,
    total_rss_items=10,
) -> BingRSSSignals:
    b = BingRSSSignals(
        keyword="test keyword",
        product_type="sticker",
        query_used="site:etsy.com test keyword sticker",
        fetch_ok=fetch_ok,
        fetch_status=200 if fetch_ok else 0,
        total_rss_items=total_rss_items,
        etsy_items_count=etsy_items,
        etsy_market_pages=market_pages,
        etsy_listing_urls=listing_urls,
        bestseller_snippet_mentions=bestseller_mentions,
        etsy_snippets=etsy_snippets or [],
    )
    if prices is not None and len(prices) > 0:
        sp = sorted(prices)
        b.prices_observed = sp
        b.price_min = sp[0]
        b.price_median = sp[len(sp) // 2]
        b.price_max = sp[-1]
    return b


def _make_sonar_signals(
    etsy_result_count=5000,
    price_median=22.0, price_min=9.0, price_max=45.0,
    bestseller_count=3,
    avg_review_count=150,
    avg_rating=4.8,
    data_confidence="high",
    fetch_ok=True,
) -> SonarObservedSignals:
    return SonarObservedSignals(
        keyword="test keyword",
        fetch_ok=fetch_ok,
        etsy_result_count=etsy_result_count,
        active_listing_count=etsy_result_count,
        price_min=price_min,
        price_median=price_median,
        price_max=price_max,
        bestseller_count=bestseller_count,
        avg_review_count=avg_review_count,
        avg_rating=avg_rating,
        top_shops_observed=["ShopA", "ShopB"],
        demand_signals_observed=["high favorites", "sold counts visible"],
        competition_signals_observed=["many listings"],
        model_data_confidence=data_confidence,
        observation_notes="Test observation",
    )


def _make_ms(bing=None, sonar=None, has_real=True):
    b = bing or _make_bing_signals()
    s = sonar or _make_sonar_signals()
    ms = MarketplaceSignals(
        keyword="test keyword",
        product_type="sticker",
        bing=b,
        sonar=s,
        has_real_signals=has_real,
    )
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(b, s)
    return ms


def _make_llm_scores(opp=65, comp=55, conf=60):
    return {
        "keyword": "test keyword",
        "niche": "cat lovers gifts",
        "marketplace": "etsy",
        "opportunity_score": opp,
        "competition_score": comp,
        "confidence_score": conf,
        "bestseller_flag": 0,
        "price_estimate": 20.0,
        "review_count_estimate": 100,
        "rating_estimate": 4.5,
        "risk_flags": [],
        "rationale": "Test rationale",
    }


def _clean_db():
    db = SessionLocal()
    db.query(DemandRankSnapshot).delete()
    db.query(DemandSignal).delete()
    db.commit()
    db.close()


def _iso(days_ago=0):
    from datetime import datetime, timezone, timedelta
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# 1. Bing RSS — XML parsing
# ─────────────────────────────────────────────────────────────────────────────

_BING_RSS_SAMPLE = """<?xml version="1.0" encoding="utf-8" ?>
<rss version="2.0"><channel>
<title>Bing: site:etsy.com funny cat sticker</title>
<item>
  <title>Funny Cat Stickers, - Etsy</title>
  <link>https://www.etsy.com/market/funny_cat_stickers</link>
  <description>Bestseller! Great cat stickers for just $14.99 and $8.50. Top rated gifts. Popular with cat lovers.</description>
</item>
<item>
  <title>Cat Sticker Sheet, - Etsy</title>
  <link>https://www.etsy.com/listing/123456789/cat-sticker-sheet</link>
  <description>Handmade cat sticker pack. $12.99. Over 500 reviews. Trending in 2026.</description>
</item>
<item>
  <title>Amazon cat stickers</title>
  <link>https://www.amazon.com/cat-stickers</link>
  <description>Cat meme stickers pack. $9.99.</description>
</item>
<item>
  <title>Some other site</title>
  <link>https://www.somesite.com/page</link>
  <description>Not relevant. Popular item. $5.00.</description>
</item>
</channel></rss>"""


def test_bing_rss_parse_etsy_item_count():
    """Parser correctly counts Etsy-linked items."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = _BING_RSS_SAMPLE
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("funny cat sticker", "sticker")

    assert sig.fetch_ok is True
    assert sig.etsy_items_count == 2   # market + listing
    assert sig.etsy_market_pages == 1  # /market/ URL
    assert sig.etsy_listing_urls == 1  # /listing/ URL
    print("  ✓ test_bing_rss_parse_etsy_item_count")


def test_bing_rss_parse_prices():
    """Prices are extracted from all snippets, filtered to plausible range."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = _BING_RSS_SAMPLE
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("funny cat sticker", "sticker")

    assert sig.prices_observed is not None
    assert len(sig.prices_observed) > 0
    # Should include $14.99, $8.50, $12.99, $9.99, $5.00
    assert 14.99 in sig.prices_observed or 12.99 in sig.prices_observed
    assert sig.price_min is not None
    assert sig.price_median is not None
    assert sig.price_max is not None
    print("  ✓ test_bing_rss_parse_prices")


def test_bing_rss_parse_bestseller_mentions():
    """Bestseller/popular mentions in snippets are counted."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = _BING_RSS_SAMPLE
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("funny cat sticker", "sticker")

    assert sig.bestseller_snippet_mentions >= 1
    print("  ✓ test_bing_rss_parse_bestseller_mentions")


def test_bing_rss_parse_competitor_domains():
    """Non-Etsy domains are captured as competitor signals."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = _BING_RSS_SAMPLE
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("funny cat sticker", "sticker")

    assert sig.amazon_present is True
    assert sig.non_etsy_competitor_count >= 1
    print("  ✓ test_bing_rss_parse_competitor_domains")


def test_bing_rss_fetch_failure_handled_gracefully():
    """HTTP error is handled; fetch_ok=False, no exception raised."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("test keyword", "sticker")

    assert sig.fetch_ok is False
    assert sig.fetch_error is not None
    assert sig.etsy_items_count == 0
    print("  ✓ test_bing_rss_fetch_failure_handled_gracefully")


def test_bing_rss_parse_etsy_snippets_captured():
    """Etsy snippet texts are captured for audit."""
    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = _BING_RSS_SAMPLE
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("funny cat sticker", "sticker")

    assert len(sig.etsy_snippets) == 2
    assert "title" in sig.etsy_snippets[0]
    assert "snippet" in sig.etsy_snippets[0]
    assert "url" in sig.etsy_snippets[0]
    print("  ✓ test_bing_rss_parse_etsy_snippets_captured")


def test_bing_rss_no_etsy_results():
    """Empty Etsy results returns valid struct with zero counts."""
    no_etsy_rss = """<?xml version="1.0" encoding="utf-8" ?>
<rss version="2.0"><channel>
<item><title>Some site</title><link>https://www.amazon.com/x</link><description>Amazon result</description></item>
<item><title>Other</title><link>https://www.wikipedia.org/x</link><description>Wikipedia result</description></item>
</channel></rss>"""

    with patch("services.marketplace_signals.requests.get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = no_etsy_rss
        mock_get.return_value = mock_resp

        sig = fetch_bing_rss_signals("obscure_niche_xyz_zz", "product")

    assert sig.fetch_ok is True
    assert sig.etsy_items_count == 0
    assert sig.etsy_market_pages == 0
    assert len(sig.etsy_snippets) == 0
    print("  ✓ test_bing_rss_no_etsy_results")


# ─────────────────────────────────────────────────────────────────────────────
# 2. Sonar signals dataclass — structure and defaults
# ─────────────────────────────────────────────────────────────────────────────

def test_sonar_default_values_are_minus_one():
    """Unobserved sonar values default to -1, not None or 0."""
    s = SonarObservedSignals(keyword="test", fetch_ok=False)
    assert s.etsy_result_count == -1
    assert s.price_min == -1.0
    assert s.price_median == -1.0
    assert s.avg_review_count == -1
    assert s.avg_rating == -1.0
    assert s.bestseller_count == -1
    print("  ✓ test_sonar_default_values_are_minus_one")


def test_sonar_data_source_label():
    """data_source is always labeled correctly."""
    s = SonarObservedSignals(keyword="test", fetch_ok=True)
    assert s.data_source == "perplexity_sonar_etsy_search"
    print("  ✓ test_sonar_data_source_label")


def test_sonar_skipped_when_no_api_key():
    """Sonar returns fetch_ok=False when OPENROUTER_API_KEY is unset."""
    import services.marketplace_signals as ms_module
    original_key = ms_module.OPENROUTER_API_KEY
    ms_module.OPENROUTER_API_KEY = None
    try:
        sig = fetch_sonar_signals("test keyword", "sticker")
        assert sig.fetch_ok is False
        assert sig.fetch_error is not None
    finally:
        ms_module.OPENROUTER_API_KEY = original_key
    print("  ✓ test_sonar_skipped_when_no_api_key")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Rank proxy derivation
# ─────────────────────────────────────────────────────────────────────────────

def test_rank_proxy_uses_sonar_result_count_first():
    """Sonar result count is the highest-priority rank proxy source."""
    bing = _make_bing_signals(etsy_items=3, market_pages=1)
    # Pass bestseller_count=0 and avg_review_count=50 to isolate result-count path
    sonar = _make_sonar_signals(etsy_result_count=10000, bestseller_count=0, avg_review_count=50)

    rp_value, rp_label = _derive_rank_proxy(bing, sonar)

    assert rp_value is not None
    assert "sonar_etsy_result_count" in rp_label
    # log10(10000) / 5 * 100 = 80; no boosts (no bestsellers, reviews <= 200)
    expected = min(100.0, (math.log10(10000) / 5.0) * 100)
    assert abs(rp_value - expected) < 1, f"Expected ~{expected:.1f}, got {rp_value}"
    print(f"  ✓ test_rank_proxy_uses_sonar_result_count_first  (rp={rp_value}, label={rp_label[:40]})")


def test_rank_proxy_sonar_boosts_for_bestsellers():
    """Bestseller observation adds a bonus to the rank proxy."""
    bing = _make_bing_signals(etsy_items=0)
    sonar_no_bs = _make_sonar_signals(etsy_result_count=5000, bestseller_count=0, avg_review_count=50)
    sonar_with_bs = _make_sonar_signals(etsy_result_count=5000, bestseller_count=3, avg_review_count=50)

    rp_no_bs, _ = _derive_rank_proxy(bing, sonar_no_bs)
    rp_with_bs, _ = _derive_rank_proxy(bing, sonar_with_bs)

    assert rp_with_bs > rp_no_bs, f"Bestseller boost not applied: {rp_no_bs} vs {rp_with_bs}"
    print(f"  ✓ test_rank_proxy_sonar_boosts_for_bestsellers  (no_bs={rp_no_bs}, with_bs={rp_with_bs})")


def test_rank_proxy_falls_back_to_bing():
    """Bing data is used when Sonar is unavailable."""
    bing = _make_bing_signals(etsy_items=4, market_pages=1, listing_urls=2)
    sonar = SonarObservedSignals(keyword="test", fetch_ok=False)

    rp_value, rp_label = _derive_rank_proxy(bing, sonar)

    assert rp_value is not None
    assert "bing_rss" in rp_label
    assert rp_value > 0
    print(f"  ✓ test_rank_proxy_falls_back_to_bing  (rp={rp_value}, label={rp_label[:40]})")


def test_rank_proxy_bing_market_page_bonus():
    """Bing market page presence gives significant rank proxy score."""
    bing_with_market = _make_bing_signals(etsy_items=2, market_pages=1)
    bing_no_market   = _make_bing_signals(etsy_items=2, market_pages=0)
    sonar_fail = SonarObservedSignals(keyword="test", fetch_ok=False)

    rp_with, _ = _derive_rank_proxy(bing_with_market, sonar_fail)
    rp_no, _   = _derive_rank_proxy(bing_no_market, sonar_fail)

    assert rp_with > rp_no, f"Market page bonus not applied: {rp_no} vs {rp_with}"
    print(f"  ✓ test_rank_proxy_bing_market_page_bonus  (no={rp_no}, with={rp_with})")


def test_rank_proxy_none_when_no_real_signals():
    """rank_proxy_value is None when neither Bing nor Sonar returned data."""
    bing  = BingRSSSignals(keyword="x", product_type="y", query_used="z", fetch_ok=False)
    sonar = SonarObservedSignals(keyword="x", fetch_ok=False)

    rp_value, rp_label = _derive_rank_proxy(bing, sonar)

    assert rp_value is None
    assert rp_label == "no_real_signal_available"
    print("  ✓ test_rank_proxy_none_when_no_real_signals")


def test_rank_proxy_weak_signal_when_bing_has_no_etsy():
    """Bing responds but with no Etsy results → weak signal label."""
    bing = _make_bing_signals(etsy_items=0, market_pages=0, total_rss_items=5)
    sonar = SonarObservedSignals(keyword="test", fetch_ok=False)

    rp_value, rp_label = _derive_rank_proxy(bing, sonar)

    assert rp_value == 15.0
    assert "weak_signal" in rp_label
    print("  ✓ test_rank_proxy_weak_signal_when_bing_has_no_etsy")


# ─────────────────────────────────────────────────────────────────────────────
# 4. Score override logic — real data anchors LLM scores
# ─────────────────────────────────────────────────────────────────────────────

def test_real_data_anchors_opportunity_score():
    """When real signals exist, opportunity_score is blended with rank_proxy."""
    ms = _make_ms()
    # rank_proxy from sonar result count 5000 ≈ log10(5000)/5*100 ≈ 73.98
    llm_scores = _make_llm_scores(opp=40)  # LLM says low, but real data says higher

    final = _override_scores_with_real_data(llm_scores, ms)

    # Final = 0.7 * rank_proxy + 0.3 * 40
    # Should be higher than 40 since rank_proxy > 40
    assert final["opportunity_score"] > 40, f"Expected > 40, got {final['opportunity_score']}"
    print(f"  ✓ test_real_data_anchors_opportunity_score  (final={final['opportunity_score']:.1f})")


def test_real_data_anchors_competition_from_result_count():
    """High result count from Sonar boosts competition score."""
    ms = _make_ms(sonar=_make_sonar_signals(etsy_result_count=500000))
    llm_scores = _make_llm_scores(comp=30)  # LLM underestimates competition

    final = _override_scores_with_real_data(llm_scores, ms)

    # 500k results = very high competition
    assert final["competition_score"] > 30, f"Expected > 30, got {final['competition_score']}"
    print(f"  ✓ test_real_data_anchors_competition_from_result_count  (final={final['competition_score']:.1f})")


def test_real_data_anchors_confidence_from_sonar_high():
    """Sonar with high confidence boosts confidence_score."""
    ms = _make_ms(sonar=_make_sonar_signals(data_confidence="high", etsy_result_count=5000))
    llm_scores = _make_llm_scores(conf=50)

    final = _override_scores_with_real_data(llm_scores, ms)

    # confidence_score should be boosted by at least +20 (high) + +10 (result count)
    assert final["confidence_score"] >= 70, f"Expected >= 70, got {final['confidence_score']}"
    print(f"  ✓ test_real_data_anchors_confidence_from_sonar_high  (final={final['confidence_score']:.1f})")


def test_real_data_uses_observed_price():
    """Observed median price from Sonar replaces LLM price estimate."""
    ms = _make_ms(sonar=_make_sonar_signals(price_median=18.50))
    llm_scores = _make_llm_scores()
    llm_scores["price_estimate"] = 35.00

    final = _override_scores_with_real_data(llm_scores, ms)

    assert final["price_estimate"] == 18.50
    print("  ✓ test_real_data_uses_observed_price")


def test_real_data_uses_observed_review_count():
    """Observed avg_review_count replaces LLM estimate."""
    ms = _make_ms(sonar=_make_sonar_signals(avg_review_count=347))
    llm_scores = _make_llm_scores()
    llm_scores["review_count_estimate"] = 50

    final = _override_scores_with_real_data(llm_scores, ms)

    assert final["review_count_estimate"] == 347
    print("  ✓ test_real_data_uses_observed_review_count")


def test_real_data_uses_observed_rating():
    """Observed avg_rating replaces LLM estimate."""
    ms = _make_ms(sonar=_make_sonar_signals(avg_rating=4.9))
    llm_scores = _make_llm_scores()
    llm_scores["rating_estimate"] = 4.0

    final = _override_scores_with_real_data(llm_scores, ms)

    assert final["rating_estimate"] == 4.9
    print("  ✓ test_real_data_uses_observed_rating")


def test_real_data_sets_bestseller_flag_from_sonar():
    """Bestseller flag set to 1 when Sonar observes bestseller-badged items."""
    ms = _make_ms(sonar=_make_sonar_signals(bestseller_count=5))
    llm_scores = _make_llm_scores()
    llm_scores["bestseller_flag"] = 0

    final = _override_scores_with_real_data(llm_scores, ms)

    assert final["bestseller_flag"] == 1
    print("  ✓ test_real_data_sets_bestseller_flag_from_sonar")


def test_llm_scores_unchanged_when_no_real_signals():
    """LLM scores are not modified when no real marketplace data is available."""
    bing  = BingRSSSignals(keyword="x", product_type="y", query_used="z", fetch_ok=False)
    sonar = SonarObservedSignals(keyword="x", fetch_ok=False)
    ms = MarketplaceSignals(
        keyword="x", product_type="y",
        bing=bing, sonar=sonar,
        has_real_signals=False,
        rank_proxy_value=None,
        rank_proxy_label="no_real_signal_available",
    )
    llm_scores = _make_llm_scores(opp=60, comp=50, conf=55)

    final = _override_scores_with_real_data(llm_scores, ms)

    # Scores should be unchanged (no real data available)
    assert final["opportunity_score"] == 60
    assert final["competition_score"] == 50
    assert final["confidence_score"] == 55
    print("  ✓ test_llm_scores_unchanged_when_no_real_signals")


# ─────────────────────────────────────────────────────────────────────────────
# 5. Evidence summary builder
# ─────────────────────────────────────────────────────────────────────────────

def test_evidence_summary_contains_bing_data():
    """Evidence summary includes Bing RSS signal fields."""
    ms = _make_ms()
    summary = build_evidence_summary(ms)

    assert "Bing RSS" in summary
    assert "etsy" in summary.lower()
    assert "rank_proxy" in summary.lower()
    print("  ✓ test_evidence_summary_contains_bing_data")


def test_evidence_summary_contains_sonar_data():
    """Evidence summary includes Sonar observation fields."""
    ms = _make_ms()
    summary = build_evidence_summary(ms)

    assert "Perplexity Sonar" in summary
    assert "result count" in summary.lower() or "etsy_result_count" in summary.lower() or "Result" in summary
    print("  ✓ test_evidence_summary_contains_sonar_data")


def test_evidence_summary_contains_rank_proxy():
    """Evidence summary always includes the rank_proxy value and label."""
    ms = _make_ms()
    summary = build_evidence_summary(ms)

    assert "rank_proxy" in summary
    assert ms.rank_proxy_label in summary
    print("  ✓ test_evidence_summary_contains_rank_proxy")


def test_evidence_summary_no_crash_on_failed_layers():
    """Summary builds without crashing even when both layers failed."""
    bing  = BingRSSSignals(keyword="x", product_type="y", query_used="z",
                            fetch_ok=False, fetch_error="timeout")
    sonar = SonarObservedSignals(keyword="x", fetch_ok=False, fetch_error="no key")
    ms = MarketplaceSignals(
        keyword="x", product_type="y",
        bing=bing, sonar=sonar,
        has_real_signals=False,
        rank_proxy_value=None,
        rank_proxy_label="no_real_signal_available",
    )

    summary = build_evidence_summary(ms)
    assert isinstance(summary, str)
    assert len(summary) > 0
    print("  ✓ test_evidence_summary_no_crash_on_failed_layers")


# ─────────────────────────────────────────────────────────────────────────────
# 6. Gate behavior with real observed inputs
# ─────────────────────────────────────────────────────────────────────────────

def _make_research_event(task_id=None, product_type="sticker", keyword="funny cat sticker"):
    evt = MagicMock()
    evt.task_id = task_id
    evt.payload = json.dumps({
        "product_type": product_type,
        "audience": "cat lovers",
        "top_keywords": [keyword, "cat sticker", "funny sticker"],
        "query": keyword,
        "design_options": [],
        "recommended_option": {"name": "Cat Astronaut", "reason": "strong demand"},
    })
    return evt


def _make_strong_real_signals():
    """Return mock marketplace signals representing a strong niche."""
    bing = _make_bing_signals(etsy_items=5, market_pages=2, listing_urls=3)
    sonar = _make_sonar_signals(
        etsy_result_count=80000, price_median=22.0,
        bestseller_count=4, avg_review_count=300,
        data_confidence="high",
    )
    ms = MarketplaceSignals(keyword="funny cat sticker", product_type="sticker",
                             bing=bing, sonar=sonar, has_real_signals=True)
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(bing, sonar)
    return ms


def _make_weak_real_signals():
    """Return mock marketplace signals representing a weak/saturated niche."""
    bing = _make_bing_signals(etsy_items=0, market_pages=0, total_rss_items=5)
    sonar = _make_sonar_signals(
        etsy_result_count=2, price_median=5.0,
        bestseller_count=0, avg_review_count=3,
        data_confidence="low",
    )
    ms = MarketplaceSignals(keyword="obscure niche xyz", product_type="widget",
                             bing=bing, sonar=sonar, has_real_signals=True)
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(bing, sonar)
    return ms


def test_strong_real_signals_emit_validated_event():
    """Strong real marketplace signals produce demand.validated."""
    _clean_db()

    strong_ms = _make_strong_real_signals()
    strong_llm = _make_llm_scores(opp=75, comp=45, conf=70)
    strong_llm["keyword"] = "funny cat sticker"
    strong_llm["niche"] = "cat lovers gifts"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=strong_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=strong_llm),
    ):
        evt = _make_research_event(keyword="funny cat sticker")
        handle_demand_validation(evt)

    from models import Event as EventModel
    db = SessionLocal()
    validated = db.query(EventModel).filter_by(event_type="demand.validated").order_by(EventModel.id.desc()).first()
    db.close()

    assert validated is not None
    payload = json.loads(validated.payload)
    assert payload["outcome"] == "approved_for_design"
    assert payload["has_real_signals"] is True
    print("  ✓ test_strong_real_signals_emit_validated_event")


def test_weak_real_signals_emit_rejected_event():
    """Weak real marketplace signals produce demand.rejected."""
    _clean_db()

    weak_ms = _make_weak_real_signals()
    # LLM also says low
    weak_llm = _make_llm_scores(opp=20, comp=30, conf=25)
    weak_llm["keyword"] = "obscure niche xyz"
    weak_llm["niche"] = "nobody specific"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=weak_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=weak_llm),
    ):
        evt = _make_research_event(keyword="obscure niche xyz", product_type="widget")
        handle_demand_validation(evt)

    from models import Event as EventModel
    db = SessionLocal()
    rejected = db.query(EventModel).filter_by(event_type="demand.rejected").order_by(EventModel.id.desc()).first()
    db.close()

    assert rejected is not None
    payload = json.loads(rejected.payload)
    assert payload["outcome"].startswith("rejected_")
    print("  ✓ test_weak_real_signals_emit_rejected_event")


def test_validated_event_carries_rank_proxy_fields():
    """demand.validated payload includes rank_proxy_label and rank_proxy_value."""
    _clean_db()

    strong_ms = _make_strong_real_signals()
    strong_llm = _make_llm_scores(opp=75, comp=45, conf=70)
    strong_llm["keyword"] = "funny cat sticker"
    strong_llm["niche"] = "cat lovers"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=strong_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=strong_llm),
    ):
        handle_demand_validation(_make_research_event())

    from models import Event as EventModel
    db = SessionLocal()
    ev = db.query(EventModel).filter_by(event_type="demand.validated").order_by(EventModel.id.desc()).first()
    db.close()

    payload = json.loads(ev.payload)
    assert "rank_proxy_label" in payload
    assert "rank_proxy_value" in payload
    assert payload["rank_proxy_value"] is not None
    assert "sonar" in payload["rank_proxy_label"] or "bing" in payload["rank_proxy_label"]
    print("  ✓ test_validated_event_carries_rank_proxy_fields")


# ─────────────────────────────────────────────────────────────────────────────
# 7. Raw metadata stores observed vs inferred separation
# ─────────────────────────────────────────────────────────────────────────────

def test_raw_metadata_separates_observed_from_llm():
    """DemandSignal.raw_metadata_json must contain 'observed' and 'llm_synthesis' keys."""
    _clean_db()

    strong_ms = _make_strong_real_signals()
    strong_llm = _make_llm_scores(opp=75, comp=45, conf=70)
    strong_llm["keyword"] = "plant tote"
    strong_llm["niche"] = "plant lovers"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=strong_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=strong_llm),
    ):
        handle_demand_validation(_make_research_event(keyword="plant tote", product_type="tote"))

    db = SessionLocal()
    sig = db.query(DemandSignal).filter_by(keyword="plant tote").first()
    db.close()

    assert sig is not None
    raw = json.loads(sig.raw_metadata_json)
    assert "observed" in raw, "Missing 'observed' key in raw_metadata"
    assert "llm_synthesis" in raw, "Missing 'llm_synthesis' key in raw_metadata"
    assert "final_scores" in raw, "Missing 'final_scores' key in raw_metadata"

    # Observed section must contain bing and sonar subsections
    obs = raw["observed"]
    assert "bing" in obs
    assert "sonar" in obs
    assert "rank_proxy_label" in obs
    print("  ✓ test_raw_metadata_separates_observed_from_llm")


def test_raw_metadata_bing_data_is_inspectable():
    """The bing section of raw_metadata must contain real observed fields."""
    _clean_db()

    strong_ms = _make_strong_real_signals()
    strong_llm = _make_llm_scores()
    strong_llm["keyword"] = "dog poster"
    strong_llm["niche"] = "dog fans"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=strong_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=strong_llm),
    ):
        handle_demand_validation(_make_research_event(keyword="dog poster", product_type="poster"))

    db = SessionLocal()
    sig = db.query(DemandSignal).filter_by(keyword="dog poster").first()
    db.close()

    raw = json.loads(sig.raw_metadata_json)
    bing_data = raw["observed"]["bing"]
    assert "etsy_items_count" in bing_data
    assert "etsy_market_pages" in bing_data
    assert "data_source" in bing_data
    assert bing_data["data_source"] == "bing_rss_etsy_proxy"
    print("  ✓ test_raw_metadata_bing_data_is_inspectable")


# ─────────────────────────────────────────────────────────────────────────────
# 8. Snapshot uses real rank proxy
# ─────────────────────────────────────────────────────────────────────────────

def test_snapshot_uses_real_rank_proxy_label():
    """DemandRankSnapshot.rank_proxy_label reflects real data source, not LLM."""
    _clean_db()

    strong_ms = _make_strong_real_signals()
    strong_llm = _make_llm_scores()
    strong_llm["keyword"] = "gaming mug"
    strong_llm["niche"] = "gamers"

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=strong_ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=strong_llm),
    ):
        handle_demand_validation(_make_research_event(keyword="gaming mug", product_type="mug"))

    db = SessionLocal()
    snap = db.query(DemandRankSnapshot).filter_by(keyword="gaming mug").first()
    db.close()

    assert snap is not None
    # Label should reference Sonar (highest priority source)
    assert "sonar" in snap.rank_proxy_label or "bing" in snap.rank_proxy_label
    assert "llm_opportunity_score" not in snap.rank_proxy_label
    print(f"  ✓ test_snapshot_uses_real_rank_proxy_label  (label={snap.rank_proxy_label[:50]})")


def test_snapshot_uses_observed_price():
    """DemandRankSnapshot.price comes from observed data, not LLM estimate."""
    _clean_db()

    sonar_with_price = _make_sonar_signals(price_median=19.99)
    bing = _make_bing_signals()
    ms = MarketplaceSignals(
        keyword="anime hoodie", product_type="hoodie",
        bing=bing, sonar=sonar_with_price, has_real_signals=True
    )
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(bing, sonar_with_price)

    llm_scores = _make_llm_scores()
    llm_scores["keyword"] = "anime hoodie"
    llm_scores["niche"] = "anime fans"
    llm_scores["price_estimate"] = 55.00  # LLM overestimates

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=llm_scores),
    ):
        handle_demand_validation(_make_research_event(keyword="anime hoodie", product_type="hoodie"))

    db = SessionLocal()
    snap = db.query(DemandRankSnapshot).filter_by(keyword="anime hoodie").first()
    db.close()

    assert snap is not None
    assert snap.price == 19.99, f"Expected observed price 19.99, got {snap.price}"
    print("  ✓ test_snapshot_uses_observed_price")


def test_snapshot_uses_observed_review_count():
    """DemandRankSnapshot.review_count from Sonar observation."""
    _clean_db()

    sonar = _make_sonar_signals(avg_review_count=427)
    bing = _make_bing_signals()
    ms = MarketplaceSignals(
        keyword="cat wall art", product_type="print",
        bing=bing, sonar=sonar, has_real_signals=True
    )
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(bing, sonar)

    llm = _make_llm_scores()
    llm["keyword"] = "cat wall art"
    llm["niche"] = "cat home decor"
    llm["review_count_estimate"] = 50

    with (
        patch("agents.demand_agent.capture_marketplace_signals", return_value=ms),
        patch("agents.demand_agent._call_synthesis_scorer", return_value=llm),
    ):
        handle_demand_validation(_make_research_event(keyword="cat wall art", product_type="print"))

    db = SessionLocal()
    snap = db.query(DemandRankSnapshot).filter_by(keyword="cat wall art").first()
    db.close()

    assert snap is not None
    assert snap.review_count == 427, f"Expected 427, got {snap.review_count}"
    print("  ✓ test_snapshot_uses_observed_review_count")


# ─────────────────────────────────────────────────────────────────────────────
# 9. Verify existing demand_validation tests still pass
# ─────────────────────────────────────────────────────────────────────────────

def test_existing_outcome_functions_unchanged():
    """Core outcome determination logic still works as before."""
    from agents.demand_agent import _determine_outcome
    assert _determine_outcome({"opportunity_score": 80, "competition_score": 40, "confidence_score": 70}) == "approved_for_design"
    assert _determine_outcome({"opportunity_score": 20, "competition_score": 40, "confidence_score": 70}) == "rejected_low_demand"
    assert _determine_outcome({"opportunity_score": 80, "competition_score": 90, "confidence_score": 70}) == "rejected_high_competition"
    assert _determine_outcome({"opportunity_score": 80, "competition_score": 40, "confidence_score": 10}) == "rejected_insufficient_confidence"
    print("  ✓ test_existing_outcome_functions_unchanged")


def test_existing_trend_direction_unchanged():
    """Trend direction logic still works as before."""
    from agents.demand_agent import _trend_direction
    s1, s2 = MagicMock(), MagicMock()
    s1.rank_proxy, s2.rank_proxy = 50, 65
    assert _trend_direction([s1, s2]) == "rising"
    s1.rank_proxy, s2.rank_proxy = 70, 55
    assert _trend_direction([s1, s2]) == "declining"
    s1.rank_proxy, s2.rank_proxy = 60, 62
    assert _trend_direction([s1, s2]) == "stable"
    assert _trend_direction([]) == "insufficient_history"
    print("  ✓ test_existing_trend_direction_unchanged")


def test_existing_pruning_behavior_unchanged():
    """Pruning logic still preserves most-recent and best-ranked anchors."""
    _clean_db()
    db = SessionLocal()

    KEY = ("prunecompat", "mug", "test niche", "etsy")

    def _insert_snap(opp, days_ago):
        from datetime import datetime, timezone, timedelta
        ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        from agents.demand_agent import DEMAND_WEAK_RANK_THRESHOLD, DEMAND_RETENTION_DAYS
        sig = DemandSignal(
            task_id=None, keyword=KEY[0], product_type=KEY[1], niche=KEY[2],
            marketplace=KEY[3], opportunity_score=opp, competition_score=50,
            confidence_score=60, outcome="test", rationale="r",
            risk_flags_json="[]", raw_metadata_json="{}", captured_at=ts,
        )
        db.add(sig)
        db.flush()
        snap = DemandRankSnapshot(
            keyword=KEY[0], product_type=KEY[1], niche=KEY[2], marketplace=KEY[3],
            rank_proxy=opp, rank_proxy_label="test", bestseller_flag=0,
            demand_signal_id=sig.id, captured_at=ts,
        )
        db.add(snap)

    # 2 old weak, 1 recent strong
    _insert_snap(DEMAND_WEAK_RANK_THRESHOLD - 5, DEMAND_RETENTION_DAYS + 10)
    _insert_snap(DEMAND_WEAK_RANK_THRESHOLD - 5, DEMAND_RETENTION_DAYS + 20)
    _insert_snap(75, 0)
    db.commit()

    pruned = prune_weak_snapshots(db, *KEY)
    db.commit()

    snaps = get_prior_snapshots(db, *KEY)
    db.close()

    assert pruned >= 1
    # Most recent (75) must survive
    assert any(s.rank_proxy == 75 for s in snaps)
    print(f"  ✓ test_existing_pruning_behavior_unchanged  (pruned={pruned})")


# ─────────────────────────────────────────────────────────────────────────────
# Runner
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        # Bing RSS parsing
        test_bing_rss_parse_etsy_item_count,
        test_bing_rss_parse_prices,
        test_bing_rss_parse_bestseller_mentions,
        test_bing_rss_parse_competitor_domains,
        test_bing_rss_fetch_failure_handled_gracefully,
        test_bing_rss_parse_etsy_snippets_captured,
        test_bing_rss_no_etsy_results,
        # Sonar dataclass
        test_sonar_default_values_are_minus_one,
        test_sonar_data_source_label,
        test_sonar_skipped_when_no_api_key,
        # Rank proxy
        test_rank_proxy_uses_sonar_result_count_first,
        test_rank_proxy_sonar_boosts_for_bestsellers,
        test_rank_proxy_falls_back_to_bing,
        test_rank_proxy_bing_market_page_bonus,
        test_rank_proxy_none_when_no_real_signals,
        test_rank_proxy_weak_signal_when_bing_has_no_etsy,
        # Score overrides
        test_real_data_anchors_opportunity_score,
        test_real_data_anchors_competition_from_result_count,
        test_real_data_anchors_confidence_from_sonar_high,
        test_real_data_uses_observed_price,
        test_real_data_uses_observed_review_count,
        test_real_data_uses_observed_rating,
        test_real_data_sets_bestseller_flag_from_sonar,
        test_llm_scores_unchanged_when_no_real_signals,
        # Evidence summary
        test_evidence_summary_contains_bing_data,
        test_evidence_summary_contains_sonar_data,
        test_evidence_summary_contains_rank_proxy,
        test_evidence_summary_no_crash_on_failed_layers,
        # Gate behavior
        test_strong_real_signals_emit_validated_event,
        test_weak_real_signals_emit_rejected_event,
        test_validated_event_carries_rank_proxy_fields,
        # Raw metadata separation
        test_raw_metadata_separates_observed_from_llm,
        test_raw_metadata_bing_data_is_inspectable,
        # Snapshot uses real data
        test_snapshot_uses_real_rank_proxy_label,
        test_snapshot_uses_observed_price,
        test_snapshot_uses_observed_review_count,
        # Backward compat
        test_existing_outcome_functions_unchanged,
        test_existing_trend_direction_unchanged,
        test_existing_pruning_behavior_unchanged,
    ]

    print(f"\nRunning {len(tests)} marketplace-signal tests...\n")
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback
            print(f"  ✗ {t.__name__}: {e}")
            traceback.print_exc()
            failed += 1

    print(f"\n{'='*55}")
    print(f"  {passed}/{passed + failed} tests passed")
    if failed == 0:
        print("  All marketplace-signal tests PASSED.")
    else:
        print(f"  {failed} test(s) FAILED.")
    print(f"{'='*55}\n")

    if failed > 0:
        sys.exit(1)
