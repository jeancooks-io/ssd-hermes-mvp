"""services/marketplace_signals.py
===================================
Hermes Marketplace Signal Fetcher

Captures real, externally observed marketplace signals for demand validation.
These signals are used as primary evidence in scoring decisions, replacing or
augmenting LLM-only estimates.

Two-layer architecture
----------------------
Layer 1: Bing RSS probe (always runs)
    - No API key required
    - Deterministic XML parsing, no JS execution needed
    - Extracts: Etsy result presence, competitor density, market page existence,
      price hints from snippets, niche-specific signals
    - Labeled clearly as "bing_rss_etsy_proxy"

Layer 2: Perplexity Sonar web-search (runs when OPENROUTER_API_KEY is set)
    - Uses perplexity/sonar model which grounds responses in live web search
    - Returns observed Etsy facts: result count, price range, bestseller count,
      review/rating data from actual search results
    - Labeled clearly as "perplexity_sonar_etsy_search"
    - Structured output enforced via JSON schema to prevent hallucination bleed

Observed vs inferred separation
--------------------------------
The MarketplaceSignals dataclass keeps all observed facts explicit and separate
from any model interpretation. The demand agent receives this struct and uses
it to compute scores before calling the rationale LLM.

rank_proxy derivation
---------------------
When real observed data is available, rank_proxy is set from:
  - If sonar observed result count: normalized result count score
  - If Bing RSS shows active Etsy market page: +10 bonus
  - Fallback: None (triggers LLM-only path)
The rank_proxy_label documents exactly what was used.
"""

import json
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, asdict
from typing import List, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
SONAR_MODEL = os.getenv("DEMAND_SONAR_MODEL", "perplexity/sonar")

# ── Request settings ──────────────────────────────────────────────────────────
BING_RSS_TIMEOUT = int(os.getenv("BING_RSS_TIMEOUT", "10"))
SONAR_TIMEOUT    = int(os.getenv("SONAR_TIMEOUT", "30"))

BING_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Accept": "text/html,application/xhtml+xml",
}


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class BingRSSSignals:
    """Externally observed facts from Bing RSS for a keyword on Etsy.

    All values are directly parsed from the Bing RSS XML — no LLM involved.
    """
    keyword: str
    product_type: str
    query_used: str
    fetch_ok: bool
    fetch_status: int = 0
    fetch_error: Optional[str] = None

    # Etsy presence in Bing index
    total_rss_items: int = 0
    etsy_items_count: int = 0           # # items linking to etsy.com
    etsy_market_pages: int = 0          # /market/ pages — signals active category
    etsy_listing_urls: int = 0          # /listing/ URLs — real product pages

    # Price signals from snippets
    prices_observed: List[float] = field(default_factory=list)
    price_min: Optional[float] = None
    price_median: Optional[float] = None
    price_max: Optional[float] = None

    # Demand quality signals from snippet text
    bestseller_snippet_mentions: int = 0
    popular_keyword_matches: int = 0    # "trending", "popular", "loved"

    # Competition signals
    competitor_domains: List[str] = field(default_factory=list)
    amazon_present: bool = False
    non_etsy_competitor_count: int = 0

    # Raw snippets for audit
    etsy_snippets: List[dict] = field(default_factory=list)

    # Source label — must always be present for auditability
    data_source: str = "bing_rss_etsy_proxy"


@dataclass
class SonarObservedSignals:
    """Externally observed facts returned by Perplexity Sonar live web search.

    The Sonar model reads real Etsy search results and returns what it sees.
    These are observed facts, not LLM-reasoned estimates.

    Important: structured JSON schema output is enforced to minimize hallucination.
    Values of -1 mean "not observed / not available".
    """
    keyword: str
    fetch_ok: bool
    fetch_error: Optional[str] = None

    # Etsy search result observations
    etsy_result_count: int = -1         # observed result count on Etsy search
    active_listing_count: int = -1      # observed active listings for this keyword

    # Price observations
    price_min: float = -1.0
    price_median: float = -1.0
    price_max: float = -1.0

    # Demand quality
    bestseller_count: int = -1          # bestseller-badged items observed
    avg_review_count: int = -1          # avg reviews on top listings
    avg_rating: float = -1.0            # avg rating on top listings

    # Competition
    top_shops_observed: List[str] = field(default_factory=list)

    # Supporting evidence strings
    demand_signals_observed: List[str] = field(default_factory=list)
    competition_signals_observed: List[str] = field(default_factory=list)

    # Self-reported confidence from the model about its search quality
    model_data_confidence: str = "unknown"  # "high"/"medium"/"low"/"unknown"
    observation_notes: str = ""

    # Source label
    data_source: str = "perplexity_sonar_etsy_search"


@dataclass
class MarketplaceSignals:
    """Merged observed signal package passed to the demand agent.

    Separates externally observed marketplace facts from model-inferred scoring.
    The demand agent reads this struct to compute scores before calling the
    rationale/synthesis LLM.
    """
    keyword: str
    product_type: str

    bing: Optional[BingRSSSignals] = None
    sonar: Optional[SonarObservedSignals] = None

    # Derived rank proxy from real observed data
    # Higher = better demand rank (same scale as opportunity_score: 0-100)
    rank_proxy_value: Optional[float] = None
    rank_proxy_label: str = "no_real_signal_available"

    # Whether any real external signals were successfully captured
    has_real_signals: bool = False

    def to_dict(self) -> dict:
        return {
            "keyword": self.keyword,
            "product_type": self.product_type,
            "bing": asdict(self.bing) if self.bing else None,
            "sonar": asdict(self.sonar) if self.sonar else None,
            "rank_proxy_value": self.rank_proxy_value,
            "rank_proxy_label": self.rank_proxy_label,
            "has_real_signals": self.has_real_signals,
        }


# ── Sonar JSON schema ─────────────────────────────────────────────────────────

_SONAR_SCHEMA = {
    "name": "etsy_observed_signals",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "keyword_searched": {"type": "string"},
            "etsy_result_count": {"type": "integer"},
            "active_listing_count": {"type": "integer"},
            "price_min_usd": {"type": "number"},
            "price_median_usd": {"type": "number"},
            "price_max_usd": {"type": "number"},
            "bestseller_count": {"type": "integer"},
            "avg_review_count_top_listings": {"type": "integer"},
            "avg_rating_top_listings": {"type": "number"},
            "top_shops_observed": {
                "type": "array",
                "items": {"type": "string"}
            },
            "demand_signals_observed": {
                "type": "array",
                "items": {"type": "string"}
            },
            "competition_signals_observed": {
                "type": "array",
                "items": {"type": "string"}
            },
            "data_confidence": {"type": "string"},
            "observation_notes": {"type": "string"}
        },
        "required": [
            "keyword_searched",
            "etsy_result_count",
            "active_listing_count",
            "price_min_usd",
            "price_median_usd",
            "price_max_usd",
            "bestseller_count",
            "avg_review_count_top_listings",
            "avg_rating_top_listings",
            "top_shops_observed",
            "demand_signals_observed",
            "competition_signals_observed",
            "data_confidence",
            "observation_notes"
        ],
        "additionalProperties": False
    }
}


# ── Layer 1: Bing RSS ─────────────────────────────────────────────────────────

def fetch_bing_rss_signals(keyword: str, product_type: str = "") -> BingRSSSignals:
    """Fetch and parse Bing RSS for Etsy marketplace signals.

    Uses the site:etsy.com operator so results are all Etsy pages.
    RSS format returns clean XML — no JS, no cookie negotiation needed.
    """
    # Use site: operator for clean Etsy-only result set
    query = f"site:etsy.com {keyword} {product_type}".strip()

    sig = BingRSSSignals(
        keyword=keyword,
        product_type=product_type,
        query_used=query,
        fetch_ok=False,
    )

    try:
        r = requests.get(
            "https://www.bing.com/search",
            params={"q": query, "format": "rss", "count": "10"},
            headers=BING_HEADERS,
            timeout=BING_RSS_TIMEOUT,
        )
        sig.fetch_status = r.status_code

        if r.status_code != 200:
            sig.fetch_error = f"HTTP {r.status_code}"
            return sig

        sig.fetch_ok = True
        root = ET.fromstring(r.text)
        items = root.findall(".//item")
        sig.total_rss_items = len(items)

        all_prices: List[float] = []

        for item in items:
            link  = item.findtext("link") or ""
            title = item.findtext("title") or ""
            desc  = item.findtext("description") or ""
            full  = f"{title} {desc}"

            if "etsy.com" in link:
                sig.etsy_items_count += 1
                if "/market/" in link:
                    sig.etsy_market_pages += 1
                if "/listing/" in link:
                    sig.etsy_listing_urls += 1
                sig.etsy_snippets.append({
                    "title": title[:100],
                    "snippet": desc[:250],
                    "url": link[:150],
                })
            else:
                domain_m = re.search(r"https?://(?:www\.)?([^/]+)", link)
                if domain_m:
                    domain = domain_m.group(1)
                    sig.competitor_domains.append(domain)
                    if "amazon" in domain:
                        sig.amazon_present = True

            # Price extraction
            for price_str in re.findall(
                r"(?:\$|USD\s*)(\d{1,3}(?:\.\d{1,2})?)", full
            ):
                try:
                    pf = float(price_str)
                    if 1.0 <= pf <= 500.0:
                        all_prices.append(pf)
                except ValueError:
                    pass

            # Demand quality signals
            if re.search(
                r"best.?seller|#1\s+best|top.?rated|popular|trending|most.+loved",
                full,
                re.IGNORECASE,
            ):
                sig.bestseller_snippet_mentions += 1

            if re.search(r"popular|trending|loved|favorite|gift", full, re.IGNORECASE):
                sig.popular_keyword_matches += 1

        # Competitors
        unique_domains = list(dict.fromkeys(sig.competitor_domains))  # deduplicate, preserve order
        sig.competitor_domains = unique_domains
        sig.non_etsy_competitor_count = len(
            [d for d in unique_domains if "etsy" not in d]
        )

        # Price summary
        if all_prices:
            sp = sorted(all_prices)
            sig.prices_observed = sp
            sig.price_min = sp[0]
            sig.price_median = sp[len(sp) // 2]
            sig.price_max = sp[-1]

    except ET.ParseError as e:
        sig.fetch_ok = False
        sig.fetch_error = f"XML parse error: {e}"
    except requests.RequestException as e:
        sig.fetch_ok = False
        sig.fetch_error = f"Request error: {e}"

    return sig


# ── Layer 2: Perplexity Sonar ─────────────────────────────────────────────────

def fetch_sonar_signals(
    keyword: str,
    product_type: str,
    audience: str = "",
) -> SonarObservedSignals:
    """Use Perplexity Sonar to observe real Etsy search results.

    Sonar performs a live web search and returns what it actually sees on
    Etsy, not what it estimates from training data.

    Returns SonarObservedSignals with fetch_ok=False if:
    - OPENROUTER_API_KEY is not set
    - The model is unavailable or times out
    - JSON parsing fails

    All values default to -1 (= not observed), which the demand agent treats
    as "no sonar data" and falls back to Bing + LLM scoring.
    """
    sig = SonarObservedSignals(keyword=keyword, fetch_ok=False)

    if not OPENROUTER_API_KEY:
        sig.fetch_error = "OPENROUTER_API_KEY not set — sonar search skipped"
        return sig

    audience_hint = f" (target audience: {audience})" if audience else ""
    prompt = f"""Search Etsy.com right now for: "{keyword}" (product type: {product_type}{audience_hint})

Look at the actual Etsy search results page and report ONLY what you can directly observe:
- Total number of results/listings shown for this search
- Price range (min, median, max in USD) from visible listings
- How many listings have a "Bestseller" badge
- Average review count on the top 5 visible listings
- Average rating on the top 5 visible listings
- Names of any specific shops appearing on the first page
- Any visible signals of strong demand (sold counts, favorites, "popular now" labels)
- Any visible signals of high competition (many listings, saturated price points)

Use -1 for any value you cannot directly observe.
Report data_confidence as "high", "medium", or "low" based on how clearly you can see Etsy results.
Do NOT estimate or infer — only report what you can see."""

    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": SONAR_MODEL,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are an Etsy marketplace observer. "
                            "You search Etsy and report ONLY what you directly see — "
                            "never estimate or infer. Use -1 for unobserved values."
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": _SONAR_SCHEMA,
                },
            },
            timeout=SONAR_TIMEOUT,
        )

        if response.status_code != 200:
            sig.fetch_error = f"HTTP {response.status_code}: {response.text[:200]}"
            return sig

        data = response.json()
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content) if isinstance(content, str) else content

        sig.fetch_ok = True
        sig.etsy_result_count    = int(parsed.get("etsy_result_count", -1))
        sig.active_listing_count = int(parsed.get("active_listing_count", -1))
        sig.price_min            = float(parsed.get("price_min_usd", -1.0))
        sig.price_median         = float(parsed.get("price_median_usd", -1.0))
        sig.price_max            = float(parsed.get("price_max_usd", -1.0))
        sig.bestseller_count     = int(parsed.get("bestseller_count", -1))
        sig.avg_review_count     = int(parsed.get("avg_review_count_top_listings", -1))
        sig.avg_rating           = float(parsed.get("avg_rating_top_listings", -1.0))
        sig.top_shops_observed       = parsed.get("top_shops_observed", [])
        sig.demand_signals_observed  = parsed.get("demand_signals_observed", [])
        sig.competition_signals_observed = parsed.get("competition_signals_observed", [])
        sig.model_data_confidence    = parsed.get("data_confidence", "unknown")
        sig.observation_notes        = parsed.get("observation_notes", "")

    except (requests.RequestException, json.JSONDecodeError, KeyError) as e:
        sig.fetch_ok = False
        sig.fetch_error = str(e)

    return sig


# ── Rank proxy derivation ─────────────────────────────────────────────────────

def _derive_rank_proxy(
    bing: BingRSSSignals,
    sonar: Optional[SonarObservedSignals],
) -> tuple:
    """Compute rank_proxy and label from observed data.

    Priority:
    1. Sonar etsy_result_count (highest fidelity — real observed number)
    2. Sonar bestseller_count + avg_review_count composite
    3. Bing etsy_market_page presence + Etsy item count
    4. No real signal → return None, "no_real_signal_available"

    rank_proxy is normalized to 0-100 where higher = stronger demand signal.
    This is the same scale as opportunity_score so it can be compared across
    historical snapshots.
    """
    # ── Priority 1: Sonar result count ────────────────────────────────────────
    if sonar and sonar.fetch_ok and sonar.etsy_result_count > 0:
        count = sonar.etsy_result_count
        # Normalize: 0 results = 0, 100k+ results = 100
        # Using log scale: log10(count) / log10(100_000) * 100
        import math
        normalized = min(100.0, (math.log10(max(1, count)) / 5.0) * 100)

        # Boost if bestsellers observed
        if sonar.bestseller_count > 0:
            normalized = min(100.0, normalized + 5)
        # Boost if high review counts
        if sonar.avg_review_count > 200:
            normalized = min(100.0, normalized + 5)

        label = (
            f"sonar_etsy_result_count_{count}_normalized_log10"
            f"{'+bestseller' if sonar.bestseller_count > 0 else ''}"
            f"{'+reviews_gt200' if sonar.avg_review_count > 200 else ''}"
        )
        return round(normalized, 1), label

    # ── Priority 2: Sonar composite (review count only) ──────────────────────
    if sonar and sonar.fetch_ok and sonar.avg_review_count > 0:
        # Normalize review count: 0 = 0, 1000+ = 80 (leaves room for result count bonus)
        import math
        normalized = min(80.0, (math.log10(max(1, sonar.avg_review_count)) / 3.0) * 80)
        label = f"sonar_avg_review_count_{sonar.avg_review_count}_normalized_log10"
        return round(normalized, 1), label

    # ── Priority 3: Bing proxy ────────────────────────────────────────────────
    if bing.fetch_ok and bing.etsy_items_count > 0:
        # Scoring rubric:
        # - Etsy market page found: strong demand signal (+40)
        # - Etsy items in results: moderate signal (+10 per item, cap 30)
        # - Listing pages found: high confidence (+10)
        # - Price data present: confidence boost (+10)
        score = 0.0
        if bing.etsy_market_pages > 0:
            score += 40.0
        score += min(30.0, bing.etsy_items_count * 10.0)
        if bing.etsy_listing_urls > 0:
            score += 10.0
        if bing.prices_observed:
            score += 10.0
        if bing.bestseller_snippet_mentions > 0:
            score += 5.0
        label = (
            f"bing_rss_etsy_items_{bing.etsy_items_count}"
            f"_market_{bing.etsy_market_pages}"
            f"_listings_{bing.etsy_listing_urls}"
        )
        return round(min(score, 95.0), 1), label

    # ── Priority 4: Bing found nothing → very low signal ─────────────────────
    if bing.fetch_ok and bing.total_rss_items > 0 and bing.etsy_items_count == 0:
        # Bing responded but Etsy didn't appear → weak signal
        return 15.0, "bing_rss_no_etsy_results_weak_signal"

    # ── Fallback: no real signal ──────────────────────────────────────────────
    return None, "no_real_signal_available"


# ── Main entry point ──────────────────────────────────────────────────────────

def capture_marketplace_signals(
    keyword: str,
    product_type: str,
    audience: str = "",
) -> MarketplaceSignals:
    """Capture real marketplace signals for a keyword/product_type.

    Always runs Bing RSS (fast, no key required).
    Runs Sonar if OPENROUTER_API_KEY is set.
    Derives rank_proxy from the best available observed data.
    """
    ms = MarketplaceSignals(keyword=keyword, product_type=product_type)

    # Layer 1: Bing RSS (always)
    print(f"[MarketplaceSignals] Fetching Bing RSS for {keyword!r}/{product_type}")
    ms.bing = fetch_bing_rss_signals(keyword, product_type)

    # Layer 2: Sonar (when key available)
    if OPENROUTER_API_KEY:
        print(f"[MarketplaceSignals] Fetching Sonar signals for {keyword!r}/{product_type}")
        ms.sonar = fetch_sonar_signals(keyword, product_type, audience)
    else:
        ms.sonar = SonarObservedSignals(
            keyword=keyword,
            fetch_ok=False,
            fetch_error="OPENROUTER_API_KEY not set",
        )

    # Derive rank proxy
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(ms.bing, ms.sonar)

    # Mark whether we got any real external signals
    ms.has_real_signals = bool(
        (ms.bing.fetch_ok and ms.bing.etsy_items_count > 0)
        or (ms.sonar and ms.sonar.fetch_ok)
    )

    return ms


def build_evidence_summary(ms: MarketplaceSignals) -> str:
    """Return a concise plaintext evidence summary for injection into the scoring LLM prompt.

    This is the bridge between observed facts and the synthesis/rationale LLM.
    """
    lines = [f"=== Observed Marketplace Evidence for '{ms.keyword}' ({ms.product_type}) ==="]

    if ms.bing and ms.bing.fetch_ok:
        lines.append(f"\n[Bing RSS — Etsy Index Probe]")
        lines.append(f"  Etsy results in Bing index: {ms.bing.etsy_items_count}")
        lines.append(f"  Etsy /market/ pages found: {ms.bing.etsy_market_pages}  (indicates active niche category)")
        lines.append(f"  Etsy /listing/ pages found: {ms.bing.etsy_listing_urls}")
        lines.append(f"  Bestseller mentions in snippets: {ms.bing.bestseller_snippet_mentions}")
        if ms.bing.prices_observed:
            lines.append(
                f"  Prices from snippets: min=${ms.bing.price_min:.2f} "
                f"median=${ms.bing.price_median:.2f} max=${ms.bing.price_max:.2f}"
            )
        if ms.bing.etsy_snippets:
            lines.append(f"  Etsy snippet samples:")
            for s in ms.bing.etsy_snippets[:3]:
                lines.append(f"    • {s['title'][:60]}: {s['snippet'][:100]}")
        if ms.bing.amazon_present:
            lines.append(f"  Amazon also present (competition signal)")
        lines.append(f"  Competitor domains observed: {ms.bing.competitor_domains[:5]}")
    else:
        lines.append(f"\n[Bing RSS] fetch failed: {ms.bing.fetch_error if ms.bing else 'not run'}")

    if ms.sonar and ms.sonar.fetch_ok:
        lines.append(f"\n[Perplexity Sonar — Live Etsy Search]")
        lines.append(f"  Etsy result count observed: {ms.sonar.etsy_result_count}")
        if ms.sonar.price_min >= 0:
            lines.append(
                f"  Price range observed: ${ms.sonar.price_min:.2f} – "
                f"${ms.sonar.price_median:.2f} – ${ms.sonar.price_max:.2f}"
            )
        lines.append(f"  Bestseller-badged listings seen: {ms.sonar.bestseller_count}")
        lines.append(f"  Avg review count (top 5): {ms.sonar.avg_review_count}")
        lines.append(f"  Avg rating (top 5): {ms.sonar.avg_rating}")
        if ms.sonar.demand_signals_observed:
            lines.append(f"  Demand signals: {'; '.join(ms.sonar.demand_signals_observed[:5])}")
        if ms.sonar.competition_signals_observed:
            lines.append(f"  Competition signals: {'; '.join(ms.sonar.competition_signals_observed[:5])}")
        lines.append(f"  Sonar data confidence: {ms.sonar.model_data_confidence}")
        if ms.sonar.observation_notes:
            lines.append(f"  Notes: {ms.sonar.observation_notes}")
    elif ms.sonar:
        lines.append(f"\n[Perplexity Sonar] not available: {ms.sonar.fetch_error}")

    lines.append(f"\n[Derived Rank Proxy]")
    lines.append(f"  rank_proxy: {ms.rank_proxy_value}  ({ms.rank_proxy_label})")
    lines.append(f"  has_real_signals: {ms.has_real_signals}")

    return "\n".join(lines)
