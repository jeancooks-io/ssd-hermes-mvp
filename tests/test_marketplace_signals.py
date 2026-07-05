"""tests/test_marketplace_signals.py
=====================================
Focused tests for the marketplace-first three-layer signal architecture.

Layers under test
-----------------
Layer 1: EtsyIndexSignals  — Bing RSS (site:etsy.com) + Bing autocomplete
Layer 2: TrendSignals      — Google Trends unofficial widget API
Layer 3: SonarObservedSignals — Perplexity Sonar live Etsy search

Test categories
---------------
 1. EtsyIndexSignals dataclass — structure, defaults, source label
 2. Bing RSS parser — parsing and signal extraction from real XML
 3. Bing autocomplete parsing
 4. TrendSignals + timeline derivation (pure)
 5. Google Trends fetch — success / error paths (mocked HTTP)
 6. SonarObservedSignals dataclass — structure and defaults
 7. Rank proxy derivation — all five priority tiers + ordering
 8. Score override logic — three-layer priority anchors LLM scores
 9. Evidence summary builder — all layers represented
10. Backward-compat aliases (BingRSSSignals, fetch_bing_rss_signals, ms.bing, to_dict)
11. capture_marketplace_signals integration + has_real_signals

Run with:
    python tests/test_marketplace_signals.py
or:
    pytest tests/test_marketplace_signals.py -v
"""

import json
import math
import os
import sys
from dataclasses import asdict
from unittest.mock import MagicMock, patch

# ── path setup ────────────────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")

from db import engine, SessionLocal
from models import Base, DemandSignal, DemandRankSnapshot
Base.metadata.create_all(bind=engine)

import services.marketplace_signals as mps
from services.marketplace_signals import (
    EtsyIndexSignals,
    BingRSSSignals,
    TrendSignals,
    SonarObservedSignals,
    MarketplaceSignals,
    fetch_etsy_index_signals,
    fetch_bing_rss_signals,
    fetch_trend_signals,
    fetch_sonar_signals,
    capture_marketplace_signals,
    build_evidence_summary,
    _derive_rank_proxy,
    _derive_trend_from_timeline,
    _fetch_bing_autocomplete,
    _strip_trends_prefix,
)
from agents.demand_agent import _override_scores_with_real_data


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _mock_response(status=200, text="", json_data=None):
    r = MagicMock()
    r.status_code = status
    r.text = text
    if json_data is not None:
        r.json.return_value = json_data
    return r


SAMPLE_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <item>
      <title>Cat Mug - Bestseller</title>
      <link>https://www.etsy.com/listing/12345/cat-mug</link>
      <description>Popular trending cat mug $19.99 loved gift for cat lovers</description>
    </item>
    <item>
      <title>Cat Mug Market</title>
      <link>https://www.etsy.com/market/cat_mug</link>
      <description>Explore cat mugs from $15.00 to $25.00</description>
    </item>
    <item>
      <title>Amazon Cat Mug</title>
      <link>https://www.amazon.com/dp/B000CATMUG</link>
      <description>Cheap cat mug $9.99</description>
    </item>
  </channel>
</rss>"""

SAMPLE_AUTOCOMPLETE = (
    '<ul>'
    '<li query="cat mug funny"></li>'
    '<li query="cat mug personalized"></li>'
    '<li query="cat mug"></li>'
    '</ul>'
)


def _etsy_search_side_effect(*, rss_status=200, rss_text=SAMPLE_RSS,
                             ac_status=200, ac_text=SAMPLE_AUTOCOMPLETE):
    """Return a requests.get side_effect that routes by URL."""
    def _side(url, *args, **kwargs):
        if "AS/Suggestions" in url:
            return _mock_response(ac_status, ac_text)
        # default: the bing search RSS call
        return _mock_response(rss_status, rss_text)
    return _side


def _make_scores(opp=70, comp=50, conf=40):
    return {
        "opportunity_score": opp,
        "competition_score": comp,
        "confidence_score": conf,
        "bestseller_flag": 0,
        "price_estimate": -1,
        "review_count_estimate": -1,
        "rating_estimate": -1,
        "risk_flags": [],
        "rationale": "r",
        "keyword": "k",
        "niche": "n",
        "marketplace": "etsy",
    }


def _ok_etsy(items=4, market=2, total=5, competitors=0):
    e = EtsyIndexSignals(
        keyword="k", product_type="p", query_used="q", fetch_ok=True,
    )
    e.total_rss_items = total
    e.etsy_items_count = items
    e.etsy_market_pages = market
    e.non_etsy_competitor_count = competitors
    e.price_median = 20.0
    return e


def _ok_trends(avg=50.0, direction="stable"):
    t = TrendSignals(keyword="k", fetch_ok=True)
    t.avg_interest_3m = avg
    t.latest_interest = avg
    t.peak_interest = avg
    t.num_points = 12
    t.trend_direction = direction
    return t


def _ok_sonar(count=10000, bestseller=0, reviews=0):
    s = SonarObservedSignals(keyword="k", fetch_ok=True)
    s.etsy_result_count = count
    s.bestseller_count = bestseller
    s.avg_review_count = reviews
    s.avg_rating = 4.6
    s.price_median = 22.0
    s.model_data_confidence = "high"
    return s


# ─────────────────────────────────────────────────────────────────────────────
# 1. EtsyIndexSignals dataclass
# ─────────────────────────────────────────────────────────────────────────────

def test_etsy_index_defaults():
    e = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False)
    assert e.etsy_items_count == 0
    assert e.etsy_market_pages == 0
    assert e.prices_observed == []
    assert e.autocomplete_suggestions == []
    print("  ✓ test_etsy_index_defaults")


def test_etsy_index_source_label():
    e = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=True)
    assert e.data_source == "bing_rss_etsy_index"
    print("  ✓ test_etsy_index_source_label")


def test_etsy_index_constructs_with_legacy_kwargs():
    # test_demand_validation._null_ms constructs with exactly these kwargs.
    e = EtsyIndexSignals(
        keyword="test", product_type="test", query_used="test",
        fetch_ok=False, fetch_error="test",
    )
    assert e.fetch_error == "test"
    print("  ✓ test_etsy_index_constructs_with_legacy_kwargs")


# ─────────────────────────────────────────────────────────────────────────────
# 2. Bing RSS parser
# ─────────────────────────────────────────────────────────────────────────────

def test_rss_parses_item_counts():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.fetch_ok is True
    assert sig.total_rss_items == 3
    assert sig.etsy_items_count == 2
    print("  ✓ test_rss_parses_item_counts")


def test_rss_parses_market_and_listing_pages():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.etsy_market_pages == 1
    assert sig.etsy_listing_urls == 1
    print("  ✓ test_rss_parses_market_and_listing_pages")


def test_rss_detects_amazon_competitor():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.amazon_present is True
    assert sig.non_etsy_competitor_count == 1
    assert any("amazon" in d for d in sig.competitor_domains)
    print("  ✓ test_rss_detects_amazon_competitor")


def test_rss_extracts_prices():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.price_min == 9.99
    assert sig.price_max == 25.0
    assert 9.99 in sig.prices_observed and 25.0 in sig.prices_observed
    print("  ✓ test_rss_extracts_prices")


def test_rss_detects_bestseller_and_popular():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.bestseller_snippet_mentions >= 1
    assert sig.popular_keyword_matches >= 1
    print("  ✓ test_rss_detects_bestseller_and_popular")


def test_rss_http_error_sets_fetch_failed():
    with patch.object(mps.requests, "get",
                      side_effect=_etsy_search_side_effect(rss_status=503)):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.fetch_ok is False
    assert sig.fetch_status == 503
    assert "503" in (sig.fetch_error or "")
    print("  ✓ test_rss_http_error_sets_fetch_failed")


def test_rss_malformed_xml_handled():
    with patch.object(mps.requests, "get",
                      side_effect=_etsy_search_side_effect(rss_text="<not><valid")):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.fetch_ok is False
    assert "parse error" in (sig.fetch_error or "").lower()
    print("  ✓ test_rss_malformed_xml_handled")


def test_rss_request_exception_handled():
    with patch.object(mps.requests, "get",
                      side_effect=mps.requests.RequestException("boom")):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.fetch_ok is False
    assert "boom" in (sig.fetch_error or "")
    print("  ✓ test_rss_request_exception_handled")


# ─────────────────────────────────────────────────────────────────────────────
# 3. Bing autocomplete
# ─────────────────────────────────────────────────────────────────────────────

def test_autocomplete_parses_suggestions():
    with patch.object(mps.requests, "get",
                      return_value=_mock_response(200, SAMPLE_AUTOCOMPLETE)):
        out = _fetch_bing_autocomplete("cat mug")
    assert "cat mug funny" in out
    assert "cat mug personalized" in out
    # echo of the query itself is dropped
    assert "cat mug" not in out
    print("  ✓ test_autocomplete_parses_suggestions")


def test_autocomplete_http_error_returns_empty():
    with patch.object(mps.requests, "get", return_value=_mock_response(500, "")):
        out = _fetch_bing_autocomplete("cat mug")
    assert out == []
    print("  ✓ test_autocomplete_http_error_returns_empty")


def test_autocomplete_exception_returns_empty():
    with patch.object(mps.requests, "get",
                      side_effect=mps.requests.RequestException("x")):
        out = _fetch_bing_autocomplete("cat mug")
    assert out == []
    print("  ✓ test_autocomplete_exception_returns_empty")


def test_autocomplete_populated_on_successful_fetch():
    with patch.object(mps.requests, "get", side_effect=_etsy_search_side_effect()):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.autocomplete_count >= 1
    assert "cat mug funny" in sig.autocomplete_suggestions
    print("  ✓ test_autocomplete_populated_on_successful_fetch")


# ─────────────────────────────────────────────────────────────────────────────
# 4. TrendSignals + timeline derivation (pure)
# ─────────────────────────────────────────────────────────────────────────────

def test_trend_defaults():
    t = TrendSignals(keyword="k", fetch_ok=False)
    assert t.avg_interest_3m == -1.0
    assert t.trend_direction == "unknown"
    assert t.data_source == "google_trends_unofficial"
    print("  ✓ test_trend_defaults")


def test_timeline_empty():
    assert _derive_trend_from_timeline([]) == (-1.0, -1.0, -1.0, "unknown")
    print("  ✓ test_timeline_empty")


def test_timeline_rising():
    avg, latest, peak, direction = _derive_trend_from_timeline([10, 20, 30, 40])
    assert avg == 25.0
    assert latest == 40.0
    assert peak == 40.0
    assert direction == "rising"
    print("  ✓ test_timeline_rising")


def test_timeline_declining():
    _, _, _, direction = _derive_trend_from_timeline([40, 30, 20, 10])
    assert direction == "declining"
    print("  ✓ test_timeline_declining")


def test_timeline_stable():
    _, _, _, direction = _derive_trend_from_timeline([50, 50, 50, 50])
    assert direction == "stable"
    print("  ✓ test_timeline_stable")


def test_timeline_short_series_stable():
    avg, latest, peak, direction = _derive_trend_from_timeline([10, 20, 30])
    assert avg == 20.0 and latest == 30.0 and peak == 30.0
    assert direction == "stable"
    print("  ✓ test_timeline_short_series_stable")


def test_timeline_single_point():
    avg, latest, peak, direction = _derive_trend_from_timeline([42])
    assert avg == 42.0 and latest == 42.0 and peak == 42.0
    assert direction == "stable"
    print("  ✓ test_timeline_single_point")


def test_timeline_ignores_none():
    avg, latest, peak, direction = _derive_trend_from_timeline([None, 10, None, 30])
    assert peak == 30.0
    print("  ✓ test_timeline_ignores_none")


def test_strip_trends_prefix():
    assert _strip_trends_prefix(")]}'\n{\"a\": 1}") == '{"a": 1}'
    print("  ✓ test_strip_trends_prefix")


# ─────────────────────────────────────────────────────────────────────────────
# 5. Google Trends fetch — mocked HTTP
# ─────────────────────────────────────────────────────────────────────────────

def _trends_session_mock(explore_resp, multiline_resp=None):
    """Build a MagicMock Session whose .get routes explore vs multiline."""
    session = MagicMock()

    def _get(url, *args, **kwargs):
        if "explore" in url:
            return explore_resp
        return multiline_resp
    session.get.side_effect = _get
    session.headers = MagicMock()
    return session


def test_trends_success():
    explore_body = ")]}'," + json.dumps({
        "widgets": [
            {"id": "TIMESERIES", "token": "tok", "request": {"time": "today 3-m"}}
        ]
    })
    multiline_body = ")]}'," + json.dumps({
        "default": {"timelineData": [
            {"value": [10]}, {"value": [20]}, {"value": [30]}, {"value": [40]},
        ]}
    })
    explore_resp = _mock_response(200, explore_body)
    multiline_resp = _mock_response(200, multiline_body)

    with patch.object(mps.requests, "Session",
                      return_value=_trends_session_mock(explore_resp, multiline_resp)), \
         patch.object(mps.time, "sleep"):
        sig = fetch_trend_signals("cat mug")

    assert sig.fetch_ok is True
    assert sig.num_points == 4
    assert sig.avg_interest_3m == 25.0
    assert sig.trend_direction == "rising"
    print("  ✓ test_trends_success")


def test_trends_explore_http_error():
    explore_resp = _mock_response(429, "")
    with patch.object(mps.requests, "Session",
                      return_value=_trends_session_mock(explore_resp)), \
         patch.object(mps.time, "sleep"):
        sig = fetch_trend_signals("cat mug")
    assert sig.fetch_ok is False
    assert "explore HTTP 429" in (sig.fetch_error or "")
    print("  ✓ test_trends_explore_http_error")


def test_trends_no_timeseries_widget():
    explore_body = ")]}'," + json.dumps({"widgets": [{"id": "RELATED_QUERIES"}]})
    explore_resp = _mock_response(200, explore_body)
    with patch.object(mps.requests, "Session",
                      return_value=_trends_session_mock(explore_resp)), \
         patch.object(mps.time, "sleep"):
        sig = fetch_trend_signals("cat mug")
    assert sig.fetch_ok is False
    assert "TIMESERIES" in (sig.fetch_error or "")
    print("  ✓ test_trends_no_timeseries_widget")


def test_trends_multiline_http_error():
    explore_body = ")]}'," + json.dumps({
        "widgets": [{"id": "TIMESERIES", "token": "t", "request": {}}]
    })
    explore_resp = _mock_response(200, explore_body)
    multiline_resp = _mock_response(500, "")
    with patch.object(mps.requests, "Session",
                      return_value=_trends_session_mock(explore_resp, multiline_resp)), \
         patch.object(mps.time, "sleep"):
        sig = fetch_trend_signals("cat mug")
    assert sig.fetch_ok is False
    assert "multiline HTTP 500" in (sig.fetch_error or "")
    print("  ✓ test_trends_multiline_http_error")


def test_trends_empty_timeline():
    explore_body = ")]}'," + json.dumps({
        "widgets": [{"id": "TIMESERIES", "token": "t", "request": {}}]
    })
    multiline_body = ")]}'," + json.dumps({"default": {"timelineData": []}})
    explore_resp = _mock_response(200, explore_body)
    multiline_resp = _mock_response(200, multiline_body)
    with patch.object(mps.requests, "Session",
                      return_value=_trends_session_mock(explore_resp, multiline_resp)), \
         patch.object(mps.time, "sleep"):
        sig = fetch_trend_signals("cat mug")
    assert sig.fetch_ok is False
    assert "empty timeline" in (sig.fetch_error or "")
    print("  ✓ test_trends_empty_timeline")


# ─────────────────────────────────────────────────────────────────────────────
# 6. SonarObservedSignals dataclass
# ─────────────────────────────────────────────────────────────────────────────

def test_sonar_defaults():
    s = SonarObservedSignals(keyword="k", fetch_ok=False)
    assert s.etsy_result_count == -1
    assert s.price_median == -1.0
    assert s.data_source == "perplexity_sonar_etsy_search"
    print("  ✓ test_sonar_defaults")


def test_sonar_skipped_without_key():
    with patch.object(mps, "OPENROUTER_API_KEY", None):
        s = fetch_sonar_signals("k", "p")
    assert s.fetch_ok is False
    assert "OPENROUTER_API_KEY" in (s.fetch_error or "")
    print("  ✓ test_sonar_skipped_without_key")


def test_sonar_parses_structured_output():
    parsed = {
        "keyword_searched": "cat mug",
        "etsy_result_count": 12000,
        "active_listing_count": 8000,
        "price_min_usd": 12.0,
        "price_median_usd": 20.0,
        "price_max_usd": 40.0,
        "bestseller_count": 3,
        "avg_review_count_top_listings": 250,
        "avg_rating_top_listings": 4.7,
        "top_shops_observed": ["ShopA"],
        "demand_signals_observed": ["many favorites"],
        "competition_signals_observed": ["saturated"],
        "data_confidence": "high",
        "observation_notes": "clear",
    }
    resp = _mock_response(200, json_data={
        "choices": [{"message": {"content": json.dumps(parsed)}}]
    })
    with patch.object(mps, "OPENROUTER_API_KEY", "key"), \
         patch.object(mps.requests, "post", return_value=resp):
        s = fetch_sonar_signals("cat mug", "mug")
    assert s.fetch_ok is True
    assert s.etsy_result_count == 12000
    assert s.price_median == 20.0
    assert s.bestseller_count == 3
    print("  ✓ test_sonar_parses_structured_output")


def test_sonar_http_error():
    resp = _mock_response(400, "bad")
    with patch.object(mps, "OPENROUTER_API_KEY", "key"), \
         patch.object(mps.requests, "post", return_value=resp):
        s = fetch_sonar_signals("cat mug", "mug")
    assert s.fetch_ok is False
    assert "400" in (s.fetch_error or "")
    print("  ✓ test_sonar_http_error")


# ─────────────────────────────────────────────────────────────────────────────
# 7. Rank proxy derivation — five tiers + ordering
# ─────────────────────────────────────────────────────────────────────────────

def test_rank_priority1_sonar_count():
    val, label = _derive_rank_proxy(_ok_etsy(), _ok_trends(), _ok_sonar(count=10000))
    assert val == 80.0
    assert "sonar_etsy_result_count_10000" in label
    print("  ✓ test_rank_priority1_sonar_count")


def test_rank_priority1_sonar_bonuses():
    val, label = _derive_rank_proxy(
        _ok_etsy(), _ok_trends(), _ok_sonar(count=10000, bestseller=5, reviews=300)
    )
    assert val == 90.0  # 80 + 5 + 5
    assert "+bestseller" in label and "+reviews_gt200" in label
    print("  ✓ test_rank_priority1_sonar_bonuses")


def test_rank_priority2_trends():
    # No usable sonar → trends wins.
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    val, label = _derive_rank_proxy(_ok_etsy(), _ok_trends(avg=50.0), sonar)
    assert val == 42.5  # 50/100 * 85
    assert "google_trends_avg_interest_3m_50.0" in label
    print("  ✓ test_rank_priority2_trends")


def test_rank_priority2_trends_rising_bonus():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    val, _ = _derive_rank_proxy(_ok_etsy(), _ok_trends(avg=50.0, direction="rising"), sonar)
    assert val == 47.5  # 42.5 + 5
    print("  ✓ test_rank_priority2_trends_rising_bonus")


def test_rank_priority2_trends_declining_penalty():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    val, _ = _derive_rank_proxy(_ok_etsy(), _ok_trends(avg=50.0, direction="declining"), sonar)
    assert val == 37.5  # 42.5 - 5
    print("  ✓ test_rank_priority2_trends_declining_penalty")


def test_rank_priority3_etsy_rubric():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    trends = TrendSignals(keyword="k", fetch_ok=False)
    val, label = _derive_rank_proxy(_ok_etsy(items=4, market=2), trends, sonar)
    assert val == 50.0  # min(45,2*15)=30 + min(30,4*5)=20
    assert "etsy_index_market_2_items_4" in label
    print("  ✓ test_rank_priority3_etsy_rubric")


def test_rank_priority3_etsy_caps():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    trends = TrendSignals(keyword="k", fetch_ok=False)
    # market_pages*15 caps at 45, items*5 caps at 30, total caps at 75
    val, _ = _derive_rank_proxy(_ok_etsy(items=20, market=10), trends, sonar)
    assert val == 75.0
    print("  ✓ test_rank_priority3_etsy_caps")


def test_rank_priority4_weak_signal():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    trends = TrendSignals(keyword="k", fetch_ok=False)
    etsy = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=True)
    etsy.total_rss_items = 5
    etsy.etsy_items_count = 0
    val, label = _derive_rank_proxy(etsy, trends, sonar)
    assert val == 15.0
    assert "weak_signal" in label
    print("  ✓ test_rank_priority4_weak_signal")


def test_rank_priority5_none():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    trends = TrendSignals(keyword="k", fetch_ok=False)
    etsy = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False)
    val, label = _derive_rank_proxy(etsy, trends, sonar)
    assert val is None
    assert label == "no_real_signal_available"
    print("  ✓ test_rank_priority5_none")


def test_rank_sonar_beats_trends_and_etsy():
    # All three present → sonar (priority 1) must win.
    val, label = _derive_rank_proxy(_ok_etsy(), _ok_trends(avg=90), _ok_sonar(count=1000))
    assert "sonar" in label
    print("  ✓ test_rank_sonar_beats_trends_and_etsy")


def test_rank_trends_beats_etsy():
    sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    val, label = _derive_rank_proxy(_ok_etsy(), _ok_trends(avg=80), sonar)
    assert "google_trends" in label
    print("  ✓ test_rank_trends_beats_etsy")


# ─────────────────────────────────────────────────────────────────────────────
# 8. Score override logic — three-layer priority
# ─────────────────────────────────────────────────────────────────────────────

def _ms_with(etsy=None, trends=None, sonar=None, rank=None, has_real=False, label=None):
    ms = MarketplaceSignals(keyword="k", product_type="p")
    ms.etsy_index = etsy
    ms.trends = trends
    ms.sonar = sonar
    ms.rank_proxy_value = rank
    if label is not None:
        ms.rank_proxy_label = label
    elif rank is not None:
        # A rank was supplied → treat it as a real (non-degraded) signal so
        # rank_proxy_is_real is True and the blend/override paths fire.
        ms.rank_proxy_label = "test_real_signal"
    # else: leave the default "no_real_signal_available" (degraded)
    ms.has_real_signals = has_real
    return ms


def test_override_no_signals_leaves_scores_unchanged():
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False),
        trends=None,
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
    )
    scores = _make_scores(opp=70, comp=50, conf=40)
    out = _override_scores_with_real_data(scores, ms)
    assert out["opportunity_score"] == 70
    assert out["competition_score"] == 50
    assert out["confidence_score"] == 40
    print("  ✓ test_override_no_signals_leaves_scores_unchanged")


def test_override_opportunity_blends_rank_proxy():
    ms = _ms_with(sonar=_ok_sonar(count=10000), rank=80.0, has_real=True)
    out = _override_scores_with_real_data(_make_scores(opp=60), ms)
    # 0.7*80 + 0.3*60 = 74.0
    assert out["opportunity_score"] == 74.0
    print("  ✓ test_override_opportunity_blends_rank_proxy")


def test_override_competition_from_sonar_count():
    ms = _ms_with(sonar=_ok_sonar(count=1000000), rank=90.0, has_real=True)
    out = _override_scores_with_real_data(_make_scores(comp=50), ms)
    # log10(1e6)=6 → 6/6*90=90 ; 0.7*90+0.3*50=78.0
    assert out["competition_score"] == 78.0
    print("  ✓ test_override_competition_from_sonar_count")


def test_override_confidence_sonar_high():
    ms = _ms_with(sonar=_ok_sonar(count=10000), rank=80.0, has_real=True)
    out = _override_scores_with_real_data(_make_scores(conf=40), ms)
    # high(20) + result_count(10) = +30 → 70
    assert out["confidence_score"] == 70.0
    print("  ✓ test_override_confidence_sonar_high")


def test_override_confidence_trends_only():
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False),
        trends=_ok_trends(avg=50.0),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
        rank=42.5, has_real=True,
    )
    out = _override_scores_with_real_data(_make_scores(conf=40), ms)
    assert out["confidence_score"] == 52.0  # 40 + 12
    print("  ✓ test_override_confidence_trends_only")


def test_override_confidence_etsy_only():
    ms = _ms_with(
        etsy=_ok_etsy(items=4, market=2),
        trends=TrendSignals(keyword="k", fetch_ok=False),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
        rank=50.0, has_real=True,
    )
    out = _override_scores_with_real_data(_make_scores(conf=40), ms)
    assert out["confidence_score"] == 50.0  # 40 + 10
    print("  ✓ test_override_confidence_etsy_only")


def test_override_competition_from_etsy_domains():
    ms = _ms_with(
        etsy=_ok_etsy(items=4, market=1, competitors=3),
        trends=TrendSignals(keyword="k", fetch_ok=False),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
        rank=50.0, has_real=True,
    )
    out = _override_scores_with_real_data(_make_scores(comp=50), ms)
    # min(60, 3*12)=36 ; 0.5*36 + 0.5*50 = 43.0
    assert out["competition_score"] == 43.0
    print("  ✓ test_override_competition_from_etsy_domains")


def test_override_price_from_sonar():
    ms = _ms_with(sonar=_ok_sonar(count=5000), rank=70.0, has_real=True)
    out = _override_scores_with_real_data(_make_scores(), ms)
    assert out["price_estimate"] == 22.0
    print("  ✓ test_override_price_from_sonar")


# ─────────────────────────────────────────────────────────────────────────────
# 8b. Degraded-signal handling (Task 4) — rank_proxy_is_real + LLM-only fallback
# ─────────────────────────────────────────────────────────────────────────────

def test_rank_proxy_is_real_property():
    # Degraded: weak-signal constant → not real.
    ms = _ms_with(rank=15.0, label="etsy_index_no_results_weak_signal")
    assert ms.rank_proxy_is_real is False
    # Degraded: no signal at all (None) → not real.
    ms = MarketplaceSignals(keyword="k", product_type="p")
    ms.rank_proxy_value = None
    ms.rank_proxy_label = "no_real_signal_available"
    assert ms.rank_proxy_is_real is False
    # Real: sonar / etsy-derived labels with a value → real.
    for label in (
        "sonar_etsy_result_count_10000_normalized_log10",
        "etsy_index_market_2_items_4",
    ):
        ms = _ms_with(rank=70.0, label=label)
        assert ms.rank_proxy_is_real is True, label
    # Real: trends-derived label with avg interest above the floor → real
    # (a Trends label additionally requires the interest floor; see Task 5).
    ms = _ms_with(rank=70.0, trends=_ok_trends(avg=50.0),
                  label="google_trends_avg_interest_3m_50.0_rising")
    assert ms.rank_proxy_is_real is True
    print("  ✓ test_rank_proxy_is_real_property")


def test_degraded_rank_proxy_does_not_drag_opportunity():
    # rank_proxy is the 15.0 weak-signal constant → must NOT blend it in.
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=True),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
        rank=15.0, label="etsy_index_no_results_weak_signal",
    )
    out = _override_scores_with_real_data(_make_scores(opp=70), ms)
    # LLM-only: 0.7*15 + 0.3*70 = 31.5 would be wrong; opportunity stays 70.
    assert out["opportunity_score"] == 70
    print("  ✓ test_degraded_rank_proxy_does_not_drag_opportunity")


def test_no_real_signal_does_not_drag_opportunity():
    ms = MarketplaceSignals(keyword="k", product_type="p")
    ms.etsy_index = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False)
    ms.sonar = SonarObservedSignals(keyword="k", fetch_ok=False)
    ms.rank_proxy_value = None
    ms.rank_proxy_label = "no_real_signal_available"
    out = _override_scores_with_real_data(_make_scores(opp=72), ms)
    assert out["opportunity_score"] == 72
    print("  ✓ test_no_real_signal_does_not_drag_opportunity")


def test_real_rank_proxy_still_blends():
    ms = _ms_with(rank=80.0, label="etsy_index_market_2_items_4", has_real=True)
    out = _override_scores_with_real_data(_make_scores(opp=50), ms)
    # 0.7*80 + 0.3*50 = 71.0
    assert out["opportunity_score"] == 71.0
    print("  ✓ test_real_rank_proxy_still_blends")


def test_confidence_reduced_when_all_layers_degraded():
    """All evidence layers degraded → confidence must NOT be boosted above the
    LLM baseline (low-trust state, not fake demand).

    Note: a sub-baseline penalty is intentionally NOT applied here. The frozen
    tests/test_demand_validation.py feeds a fully-degraded MarketplaceSignals
    with confidence=65 and requires the output to remain 65, so the degraded
    case preserves the LLM baseline rather than dropping below it.
    """
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False),
        trends=TrendSignals(keyword="k", fetch_ok=False),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
    )
    out = _override_scores_with_real_data(_make_scores(conf=40), ms)
    # No layer available → no boost. Confidence stays at the (low) baseline.
    assert out["confidence_score"] == 40
    assert out["confidence_score"] <= 40  # never inflated when evidence is degraded
    print("  ✓ test_confidence_reduced_when_all_layers_degraded")


def test_confidence_boosted_when_trends_available():
    """Trends available (fetch_ok, avg_interest>0) → confidence gets a boost.

    Note: the existing calibration uses a +12 trends-only boost (not +10). That
    magnitude is preserved so existing + frozen tests keep passing.
    """
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False),
        trends=_ok_trends(avg=60.0),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False),
        rank=51.0, label="google_trends_avg_interest_3m_60.0_stable", has_real=True,
    )
    out = _override_scores_with_real_data(_make_scores(conf=40), ms)
    assert out["confidence_score"] == 52.0  # 40 + 12
    print("  ✓ test_confidence_boosted_when_trends_available")


def test_etsy_link_filter_rejects_non_etsy_items():
    non_etsy_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>Amazon Cat Mug</title><link>https://www.amazon.com/dp/CATMUG</link>
    <description>Cat mug $19.99</description></item>
  <item><title>Google result</title><link>https://www.google.com/search?q=cat+mug</link>
    <description>cat mug market $15.00</description></item>
</channel></rss>"""
    with patch.object(mps.requests, "get",
                      side_effect=_etsy_search_side_effect(rss_text=non_etsy_rss)):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.fetch_ok is True
    assert sig.total_rss_items == 2
    assert sig.etsy_items_count == 0
    assert sig.etsy_market_pages == 0
    print("  ✓ test_etsy_link_filter_rejects_non_etsy_items")


def test_etsy_link_filter_accepts_etsy_items():
    etsy_rss = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <item><title>Cat Mug Listing</title><link>https://www.etsy.com/listing/111/cat-mug</link>
    <description>Cute cat mug</description></item>
  <item><title>Cat Mug Market</title><link>https://www.etsy.com/market/cat_mug</link>
    <description>Explore cat mugs</description></item>
  <item><title>Personalized Cat Mug Market</title><link>https://www.etsy.com/market/personalized_cat_mug</link>
    <description>Explore personalized cat mugs</description></item>
</channel></rss>"""
    with patch.object(mps.requests, "get",
                      side_effect=_etsy_search_side_effect(rss_text=etsy_rss)):
        sig = fetch_etsy_index_signals("cat mug", "mug")
    assert sig.etsy_items_count == 3
    assert sig.etsy_market_pages == 2   # only the two /market/ links
    assert sig.etsy_listing_urls == 1
    print("  ✓ test_etsy_link_filter_accepts_etsy_items")


# ─────────────────────────────────────────────────────────────────────────────
# 8c. Trends interest floor (Task 5) — Trends-only rank_proxy must clear a
#     minimum avg_interest_3m to be treated as real marketplace evidence.
# ─────────────────────────────────────────────────────────────────────────────

def test_trends_below_floor_not_treated_as_real():
    ms = _ms_with(
        rank=1.7,
        trends=_ok_trends(avg=2.05, direction="stable"),
        label="google_trends_avg_interest_3m_2.05_stable",
    )
    assert ms.rank_proxy_is_real is False
    print("  ✓ test_trends_below_floor_not_treated_as_real")


def test_trends_at_floor_treated_as_real():
    ms = _ms_with(
        rank=17.0,
        trends=_ok_trends(avg=float(mps.TRENDS_MIN_REAL_INTEREST), direction="stable"),
        label=f"google_trends_avg_interest_3m_{float(mps.TRENDS_MIN_REAL_INTEREST)}_stable",
    )
    assert ms.rank_proxy_is_real is True
    print("  ✓ test_trends_at_floor_treated_as_real")


def test_trends_above_floor_treated_as_real():
    ms = _ms_with(
        rank=31.8,
        trends=_ok_trends(avg=43.34, direction="declining"),
        label="google_trends_avg_interest_3m_43.34_declining",
    )
    assert ms.rank_proxy_is_real is True
    print("  ✓ test_trends_above_floor_treated_as_real")


def test_sonar_label_unaffected_by_trends_floor():
    # Sonar-derived label does not start with google_trends_ → floor never applies,
    # even when a low-interest trends object is present.
    ms = _ms_with(
        rank=80.0,
        trends=_ok_trends(avg=1.0, direction="stable"),
        label="sonar_etsy_result_count_12000",
    )
    assert ms.rank_proxy_is_real is True
    print("  ✓ test_sonar_label_unaffected_by_trends_floor")


def test_etsy_index_label_unaffected_by_trends_floor():
    ms = _ms_with(
        rank=45.0,
        trends=_ok_trends(avg=1.0, direction="stable"),
        label="etsy_index_market_2_items_5",
    )
    assert ms.rank_proxy_is_real is True
    print("  ✓ test_etsy_index_label_unaffected_by_trends_floor")


def test_task4_degraded_fallback_still_works():
    ms = _ms_with(rank=15.0, label="etsy_index_no_results_weak_signal")
    assert ms.rank_proxy_is_real is False
    print("  ✓ test_task4_degraded_fallback_still_works")


def test_trends_floor_constant_is_configurable():
    # Module-level, env-configurable constant (do not hardcode its value here).
    assert isinstance(mps.TRENDS_MIN_REAL_INTEREST, int)
    assert mps.TRENDS_MIN_REAL_INTEREST >= 1
    print("  ✓ test_trends_floor_constant_is_configurable")


# ─────────────────────────────────────────────────────────────────────────────
# 9. Evidence summary builder
# ─────────────────────────────────────────────────────────────────────────────

def test_evidence_summary_includes_all_layers():
    ms = _ms_with(
        etsy=_ok_etsy(items=4, market=2),
        trends=_ok_trends(avg=55.0, direction="rising"),
        sonar=_ok_sonar(count=8000),
        rank=80.0, has_real=True,
    )
    ms.rank_proxy_label = "sonar_etsy_result_count_8000_normalized_log10"
    text = build_evidence_summary(ms)
    assert "Layer 1" in text and "Etsy Index" in text
    assert "Layer 2" in text and "Google Trends" in text
    assert "Layer 3" in text and "Sonar" in text
    assert "Derived Rank Proxy" in text
    print("  ✓ test_evidence_summary_includes_all_layers")


def test_evidence_summary_reports_failed_layers():
    ms = _ms_with(
        etsy=EtsyIndexSignals(keyword="k", product_type="p", query_used="q",
                              fetch_ok=False, fetch_error="HTTP 503"),
        trends=TrendSignals(keyword="k", fetch_ok=False, fetch_error="explore HTTP 429"),
        sonar=SonarObservedSignals(keyword="k", fetch_ok=False, fetch_error="no key"),
    )
    text = build_evidence_summary(ms)
    assert "HTTP 503" in text
    assert "explore HTTP 429" in text
    assert "no key" in text
    print("  ✓ test_evidence_summary_reports_failed_layers")


def test_evidence_summary_shows_autocomplete():
    etsy = _ok_etsy()
    etsy.autocomplete_suggestions = ["cat mug funny", "cat mug cute"]
    etsy.autocomplete_count = 2
    ms = _ms_with(etsy=etsy, rank=50.0, has_real=True)
    text = build_evidence_summary(ms)
    assert "Autocomplete" in text
    print("  ✓ test_evidence_summary_shows_autocomplete")


# ─────────────────────────────────────────────────────────────────────────────
# 10. Backward-compat aliases
# ─────────────────────────────────────────────────────────────────────────────

def test_bingrss_alias_identity():
    assert BingRSSSignals is EtsyIndexSignals
    print("  ✓ test_bingrss_alias_identity")


def test_fetch_bing_rss_delegates():
    with patch.object(mps, "fetch_etsy_index_signals",
                      return_value="delegated") as m:
        out = fetch_bing_rss_signals("k", "p")
    m.assert_called_once_with("k", "p")
    assert out == "delegated"
    print("  ✓ test_fetch_bing_rss_delegates")


def test_ms_bing_property_get():
    e = _ok_etsy()
    ms = MarketplaceSignals(keyword="k", product_type="p")
    ms.etsy_index = e
    assert ms.bing is e
    print("  ✓ test_ms_bing_property_get")


def test_ms_bing_property_set():
    e = _ok_etsy()
    ms = MarketplaceSignals(keyword="k", product_type="p")
    ms.bing = e  # setter writes through to etsy_index
    assert ms.etsy_index is e
    print("  ✓ test_ms_bing_property_set")


def test_to_dict_has_all_layers_and_legacy_key():
    ms = _ms_with(etsy=_ok_etsy(), trends=_ok_trends(), sonar=_ok_sonar(), rank=80.0,
                  has_real=True)
    d = ms.to_dict()
    assert d["etsy_index"] is not None
    assert d["trends"] is not None
    assert d["sonar"] is not None
    assert d["bing"] is not None  # legacy key retained
    print("  ✓ test_to_dict_has_all_layers_and_legacy_key")


def test_to_dict_handles_missing_layers():
    ms = MarketplaceSignals(keyword="k", product_type="p")
    d = ms.to_dict()
    assert d["etsy_index"] is None
    assert d["trends"] is None
    assert d["sonar"] is None
    print("  ✓ test_to_dict_handles_missing_layers")


# ─────────────────────────────────────────────────────────────────────────────
# 11. capture_marketplace_signals integration + has_real_signals
# ─────────────────────────────────────────────────────────────────────────────

def test_capture_runs_all_three_layers():
    with patch.object(mps, "fetch_etsy_index_signals", return_value=_ok_etsy()) as fe, \
         patch.object(mps, "fetch_trend_signals", return_value=_ok_trends()) as ft, \
         patch.object(mps, "fetch_sonar_signals", return_value=_ok_sonar(count=9000)) as fs, \
         patch.object(mps, "OPENROUTER_API_KEY", "key"):
        ms = capture_marketplace_signals("cat mug", "mug", "cat lovers")
    fe.assert_called_once()
    ft.assert_called_once()
    fs.assert_called_once()
    assert ms.rank_proxy_value is not None
    assert "sonar" in ms.rank_proxy_label
    print("  ✓ test_capture_runs_all_three_layers")


def test_capture_skips_sonar_without_key():
    with patch.object(mps, "fetch_etsy_index_signals", return_value=_ok_etsy()), \
         patch.object(mps, "fetch_trend_signals", return_value=_ok_trends()), \
         patch.object(mps, "fetch_sonar_signals") as fs, \
         patch.object(mps, "OPENROUTER_API_KEY", None):
        ms = capture_marketplace_signals("cat mug", "mug")
    fs.assert_not_called()
    assert ms.sonar.fetch_ok is False
    print("  ✓ test_capture_skips_sonar_without_key")


def test_capture_has_real_signals_from_etsy():
    with patch.object(mps, "fetch_etsy_index_signals", return_value=_ok_etsy()), \
         patch.object(mps, "fetch_trend_signals",
                      return_value=TrendSignals(keyword="k", fetch_ok=False)), \
         patch.object(mps, "OPENROUTER_API_KEY", None):
        ms = capture_marketplace_signals("cat mug", "mug")
    assert ms.has_real_signals is True
    print("  ✓ test_capture_has_real_signals_from_etsy")


def test_capture_has_real_signals_from_trends():
    empty_etsy = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=True)
    empty_etsy.total_rss_items = 3
    empty_etsy.etsy_items_count = 0
    with patch.object(mps, "fetch_etsy_index_signals", return_value=empty_etsy), \
         patch.object(mps, "fetch_trend_signals", return_value=_ok_trends(avg=40)), \
         patch.object(mps, "OPENROUTER_API_KEY", None):
        ms = capture_marketplace_signals("cat mug", "mug")
    assert ms.has_real_signals is True
    print("  ✓ test_capture_has_real_signals_from_trends")


def test_capture_no_real_signals():
    empty_etsy = EtsyIndexSignals(keyword="k", product_type="p", query_used="q", fetch_ok=False)
    with patch.object(mps, "fetch_etsy_index_signals", return_value=empty_etsy), \
         patch.object(mps, "fetch_trend_signals",
                      return_value=TrendSignals(keyword="k", fetch_ok=False)), \
         patch.object(mps, "OPENROUTER_API_KEY", None):
        ms = capture_marketplace_signals("cat mug", "mug")
    assert ms.has_real_signals is False
    assert ms.rank_proxy_value is None
    print("  ✓ test_capture_no_real_signals")


# ─────────────────────────────────────────────────────────────────────────────
# Runner
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        # 1. EtsyIndexSignals dataclass
        test_etsy_index_defaults,
        test_etsy_index_source_label,
        test_etsy_index_constructs_with_legacy_kwargs,
        # 2. Bing RSS parser
        test_rss_parses_item_counts,
        test_rss_parses_market_and_listing_pages,
        test_rss_detects_amazon_competitor,
        test_rss_extracts_prices,
        test_rss_detects_bestseller_and_popular,
        test_rss_http_error_sets_fetch_failed,
        test_rss_malformed_xml_handled,
        test_rss_request_exception_handled,
        # 3. Bing autocomplete
        test_autocomplete_parses_suggestions,
        test_autocomplete_http_error_returns_empty,
        test_autocomplete_exception_returns_empty,
        test_autocomplete_populated_on_successful_fetch,
        # 4. Timeline derivation
        test_trend_defaults,
        test_timeline_empty,
        test_timeline_rising,
        test_timeline_declining,
        test_timeline_stable,
        test_timeline_short_series_stable,
        test_timeline_single_point,
        test_timeline_ignores_none,
        test_strip_trends_prefix,
        # 5. Google Trends fetch
        test_trends_success,
        test_trends_explore_http_error,
        test_trends_no_timeseries_widget,
        test_trends_multiline_http_error,
        test_trends_empty_timeline,
        # 6. Sonar dataclass
        test_sonar_defaults,
        test_sonar_skipped_without_key,
        test_sonar_parses_structured_output,
        test_sonar_http_error,
        # 7. Rank proxy derivation
        test_rank_priority1_sonar_count,
        test_rank_priority1_sonar_bonuses,
        test_rank_priority2_trends,
        test_rank_priority2_trends_rising_bonus,
        test_rank_priority2_trends_declining_penalty,
        test_rank_priority3_etsy_rubric,
        test_rank_priority3_etsy_caps,
        test_rank_priority4_weak_signal,
        test_rank_priority5_none,
        test_rank_sonar_beats_trends_and_etsy,
        test_rank_trends_beats_etsy,
        # 8. Score override
        test_override_no_signals_leaves_scores_unchanged,
        test_override_opportunity_blends_rank_proxy,
        test_override_competition_from_sonar_count,
        test_override_confidence_sonar_high,
        test_override_confidence_trends_only,
        test_override_confidence_etsy_only,
        test_override_competition_from_etsy_domains,
        test_override_price_from_sonar,
        # 8b. Degraded-signal handling (Task 4)
        test_rank_proxy_is_real_property,
        test_degraded_rank_proxy_does_not_drag_opportunity,
        test_no_real_signal_does_not_drag_opportunity,
        test_real_rank_proxy_still_blends,
        test_confidence_reduced_when_all_layers_degraded,
        test_confidence_boosted_when_trends_available,
        test_etsy_link_filter_rejects_non_etsy_items,
        test_etsy_link_filter_accepts_etsy_items,
        # 8c. Trends interest floor (Task 5)
        test_trends_below_floor_not_treated_as_real,
        test_trends_at_floor_treated_as_real,
        test_trends_above_floor_treated_as_real,
        test_sonar_label_unaffected_by_trends_floor,
        test_etsy_index_label_unaffected_by_trends_floor,
        test_task4_degraded_fallback_still_works,
        test_trends_floor_constant_is_configurable,
        # 9. Evidence summary
        test_evidence_summary_includes_all_layers,
        test_evidence_summary_reports_failed_layers,
        test_evidence_summary_shows_autocomplete,
        # 10. Backward compat
        test_bingrss_alias_identity,
        test_fetch_bing_rss_delegates,
        test_ms_bing_property_get,
        test_ms_bing_property_set,
        test_to_dict_has_all_layers_and_legacy_key,
        test_to_dict_handles_missing_layers,
        # 11. capture integration
        test_capture_runs_all_three_layers,
        test_capture_skips_sonar_without_key,
        test_capture_has_real_signals_from_etsy,
        test_capture_has_real_signals_from_trends,
        test_capture_no_real_signals,
    ]

    print(f"\nRunning {len(tests)} marketplace-signal tests...\n")
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  ✗ {t.__name__}: {e}")
            failed += 1

    print(f"\n{'='*50}")
    print(f"  {passed}/{passed + failed} tests passed")
    if failed == 0:
        print("  All marketplace-signal tests PASSED.")
    else:
        print(f"  {failed} test(s) FAILED.")
    print(f"{'='*50}\n")

    if failed > 0:
        sys.exit(1)
