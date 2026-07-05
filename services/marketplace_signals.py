"""services/marketplace_signals.py
===================================
Hermes Marketplace Signal Fetcher

Captures real, externally observed marketplace signals for demand validation.
These signals are used as primary evidence in scoring decisions, replacing or
augmenting LLM-only estimates.

Three-layer marketplace-first architecture
------------------------------------------
Layer 1: Etsy index probe (always runs, no API key required)
    - Bing RSS with the site:etsy.com operator → deterministic XML parsing
    - Bing autocomplete suggestions → real query-completion demand signal
    - Extracts: Etsy result presence, competitor density, market page existence,
      price hints from snippets, niche-specific signals, autocomplete breadth
    - Labeled clearly as "bing_rss_etsy_index"

Layer 2: Google Trends probe (always runs, no API key required)
    - Uses the unofficial Google Trends widget API (explore → multiline)
    - Returns observed interest-over-time: 3-month average, latest, peak,
      trend direction, and rising related queries
    - Labeled clearly as "google_trends_unofficial"

Layer 3: Perplexity Sonar web-search (runs when OPENROUTER_API_KEY is set)
    - Uses perplexity/sonar model which grounds responses in live web search
    - Returns observed Etsy facts: result count, price range, bestseller count,
      review/rating data from actual search results
    - Labeled clearly as "perplexity_sonar_etsy_search"
    - Structured output enforced via JSON schema to prevent hallucination bleed
    - The synthesis LLM (in the demand agent) consumes the evidence summary and
      is instructed to reason strictly from observed evidence.

Observed vs inferred separation
--------------------------------
The MarketplaceSignals dataclass keeps all observed facts explicit and separate
from any model interpretation. The demand agent receives this struct and uses
it to compute scores before calling the rationale LLM.

rank_proxy derivation (priority order)
--------------------------------------
1. Sonar etsy_result_count  → log10 normalized 0-100 (+bestseller, +reviews>200)
2. Trends avg_interest_3m   → scaled 0-85 (+rising, -declining)
3. Etsy index market pages  → rubric 0-75 (market_pages*15 cap; items*5 cap)
4. Bing responded, no Etsy  → 15.0 weak_signal
5. Nothing observed         → None / no_real_signal_available
The rank_proxy_label documents exactly what was used.

Backward compatibility
-----------------------
Layer 1 was previously named "Bing RSS". The following aliases are preserved so
existing callers/tests keep working:
    - BingRSSSignals            = EtsyIndexSignals
    - fetch_bing_rss_signals()  → fetch_etsy_index_signals()
    - MarketplaceSignals.bing   → property mirroring .etsy_index
"""

import json
import math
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
TRENDS_TIMEOUT   = int(os.getenv("TRENDS_TIMEOUT", "15"))
TRENDS_INTER_REQUEST_DELAY = float(os.getenv("TRENDS_INTER_REQUEST_DELAY", "0.5"))

# Minimum avg_interest_3m required for a Trends-only rank_proxy to be treated as
# real marketplace evidence. Long-tail multi-word phrases often under-resolve in
# Google Trends, producing low absolute values even for commercially active niches.
TRENDS_MIN_REAL_INTEREST = int(os.environ.get("TRENDS_MIN_REAL_INTEREST", "20"))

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

GOOGLE_TRENDS_EXPLORE_URL  = "https://trends.google.com/trends/api/explore"
GOOGLE_TRENDS_MULTILINE_URL = "https://trends.google.com/trends/api/widgetdata/multiline"


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class EtsyIndexSignals:
    """Externally observed facts about a keyword's presence on Etsy.

    Layer 1 of the marketplace-first architecture. All values are directly
    parsed from Bing RSS (site:etsy.com) plus Bing autocomplete — no LLM
    involved. Previously named BingRSSSignals (alias preserved below).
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

    # Bing autocomplete — real query-completion demand signal
    autocomplete_suggestions: List[str] = field(default_factory=list)
    autocomplete_count: int = 0

    # Raw snippets for audit
    etsy_snippets: List[dict] = field(default_factory=list)

    # Source label — must always be present for auditability
    data_source: str = "bing_rss_etsy_index"


# Backward-compat alias: Layer 1 used to be called "Bing RSS".
BingRSSSignals = EtsyIndexSignals


@dataclass
class TrendSignals:
    """Externally observed interest-over-time from Google Trends.

    Layer 2 of the marketplace-first architecture. Uses the unofficial Google
    Trends widget API (no API key required). Interest values follow Google's
    0-100 relative scale. Values of -1.0 mean "not observed / not available".
    """
    keyword: str
    fetch_ok: bool
    fetch_status: int = 0
    fetch_error: Optional[str] = None

    # Interest-over-time observations (Google's 0-100 relative scale)
    avg_interest_3m: float = -1.0       # mean interest over the trailing window
    latest_interest: float = -1.0       # most recent datapoint
    peak_interest: float = -1.0         # max over the window
    num_points: int = 0

    # Derived direction from the timeline (first-half vs second-half mean)
    trend_direction: str = "unknown"    # "rising"/"declining"/"stable"/"unknown"

    # Rising related queries observed by Trends
    rising_related: List[str] = field(default_factory=list)

    # Source label
    data_source: str = "google_trends_unofficial"


@dataclass
class SonarObservedSignals:
    """Externally observed facts returned by Perplexity Sonar live web search.

    Layer 3. The Sonar model reads real Etsy search results and returns what it
    sees. These are observed facts, not LLM-reasoned estimates.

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

    etsy_index: Optional[EtsyIndexSignals] = None
    trends: Optional[TrendSignals] = None
    sonar: Optional[SonarObservedSignals] = None

    # Derived rank proxy from real observed data
    # Higher = better demand rank (same scale as opportunity_score: 0-100)
    rank_proxy_value: Optional[float] = None
    rank_proxy_label: str = "no_real_signal_available"

    # Whether any real external signals were successfully captured
    has_real_signals: bool = False

    @property
    def rank_proxy_is_real(self) -> bool:
        """True only when rank_proxy reflects actual observed marketplace/trend data.

        False for the fallback/placeholder constants (the 15.0 weak-signal and the
        None no-signal case). The demand agent uses this to decide whether to blend
        rank_proxy into opportunity or fall back to LLM-only scoring — a fallback
        constant must not be blended in as if it were negative demand evidence.
        """
        label = self.rank_proxy_label or ""
        if self.rank_proxy_value is None or label in (
            "etsy_index_no_results_weak_signal",
            "no_real_signal_available",
            "",
        ):
            return False

        # Trends-only signal: only treat as real if avg interest clears the floor
        if label.startswith("google_trends_") and (
            self.trends is None
            or self.trends.avg_interest_3m < TRENDS_MIN_REAL_INTEREST
        ):
            return False

        return True

    # ── Backward-compat: Layer 1 used to be exposed as `.bing` ────────────────
    @property
    def bing(self) -> Optional[EtsyIndexSignals]:
        return self.etsy_index

    @bing.setter
    def bing(self, value: Optional[EtsyIndexSignals]) -> None:
        self.etsy_index = value

    def to_dict(self) -> dict:
        return {
            "keyword": self.keyword,
            "product_type": self.product_type,
            "etsy_index": asdict(self.etsy_index) if self.etsy_index else None,
            "trends": asdict(self.trends) if self.trends else None,
            "sonar": asdict(self.sonar) if self.sonar else None,
            # Legacy key retained for existing consumers/audit tooling.
            "bing": asdict(self.etsy_index) if self.etsy_index else None,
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


# ── Layer 1: Etsy index probe (Bing RSS + autocomplete) ───────────────────────

def _fetch_bing_autocomplete(keyword: str) -> List[str]:
    """Fetch Bing autocomplete suggestions for a keyword.

    Real query completions are a lightweight demand signal: the more (and more
    specific) completions Bing surfaces, the more search interest exists.
    Returns [] on any failure — never raises.
    """
    try:
        r = requests.get(
            "https://www.bing.com/AS/Suggestions",
            params={"pt": "page.home", "mkt": "en-us", "qry": keyword, "cvid": "0"},
            headers=BING_HEADERS,
            timeout=BING_RSS_TIMEOUT,
        )
        if r.status_code != 200:
            return []
        # Suggestions come back as HTML fragments with the completion text in
        # the `query` attribute of <li> elements.
        suggestions = re.findall(r'query="([^"]+)"', r.text)
        if not suggestions:
            # Fallback: some responses embed suggestions as plain text spans.
            suggestions = re.findall(r'<span[^>]*>([^<]+)</span>', r.text)
        # Deduplicate, preserve order, drop the echo of the query itself.
        seen = []
        for s in suggestions:
            s = s.strip()
            if s and s.lower() != keyword.lower() and s not in seen:
                seen.append(s)
        return seen[:10]
    except requests.RequestException:
        return []


def fetch_etsy_index_signals(keyword: str, product_type: str = "") -> EtsyIndexSignals:
    """Fetch and parse Etsy-index signals (Bing RSS site:etsy.com + autocomplete).

    Uses the site: operator so RSS results are all Etsy pages. RSS format
    returns clean XML — no JS, no cookie negotiation needed.
    """
    query = f"site:etsy.com {keyword} {product_type}".strip()

    sig = EtsyIndexSignals(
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

            link_lc = link.lower()
            # Bing sometimes ignores the site:etsy.com operator and returns
            # generic competitor domains. Only links that actually point to
            # etsy.com count as Etsy evidence — everything else is a competitor.
            if "etsy.com" in link_lc:
                sig.etsy_items_count += 1
                if "/market/" in link_lc:
                    sig.etsy_market_pages += 1
                if "/listing/" in link_lc:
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
        unique_domains = list(dict.fromkeys(sig.competitor_domains))  # dedupe, keep order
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

    # Autocomplete is best-effort and never fails the layer.
    if sig.fetch_ok:
        sig.autocomplete_suggestions = _fetch_bing_autocomplete(keyword)
        sig.autocomplete_count = len(sig.autocomplete_suggestions)

    return sig


def fetch_bing_rss_signals(keyword: str, product_type: str = "") -> EtsyIndexSignals:
    """Backward-compat shim. Delegates to fetch_etsy_index_signals()."""
    return fetch_etsy_index_signals(keyword, product_type)


# ── Layer 2: Google Trends (unofficial widget API) ────────────────────────────

def _derive_trend_from_timeline(values: List[float]) -> tuple:
    """Pure helper: derive (avg_3m, latest, peak, direction) from a timeline.

    `values` is the interest-over-time series (Google's 0-100 scale).
    Direction compares the mean of the first half against the second half.
    Returns (-1.0, -1.0, -1.0, "unknown") for an empty series.
    """
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return -1.0, -1.0, -1.0, "unknown"

    avg = round(sum(clean) / len(clean), 2)
    latest = float(clean[-1])
    peak = float(max(clean))

    if len(clean) < 4:
        direction = "stable"
    else:
        mid = len(clean) // 2
        first_half = sum(clean[:mid]) / mid
        second_half = sum(clean[mid:]) / (len(clean) - mid)
        delta = second_half - first_half
        if delta >= 5:
            direction = "rising"
        elif delta <= -5:
            direction = "declining"
        else:
            direction = "stable"

    return avg, latest, peak, direction


def _strip_trends_prefix(text: str) -> str:
    """Google Trends API responses are prefixed with `)]}',` — strip it."""
    idx = text.find("{")
    return text[idx:] if idx >= 0 else text


def fetch_trend_signals(keyword: str, timeframe: str = "today 3-m") -> TrendSignals:
    """Fetch interest-over-time from the unofficial Google Trends widget API.

    Flow: /explore obtains widget tokens → /widgetdata/multiline returns the
    timeline. No API key is required. Returns fetch_ok=False on any failure so
    the caller can gracefully fall back to other layers.
    """
    sig = TrendSignals(keyword=keyword, fetch_ok=False)

    session = requests.Session()
    session.headers.update(BING_HEADERS)

    try:
        # Step 1: explore → widget tokens
        explore_req = {
            "comparisonItem": [
                {"keyword": keyword, "geo": "", "time": timeframe}
            ],
            "category": 0,
            "property": "",
        }
        explore_params = {"hl": "en-US", "tz": "0", "req": json.dumps(explore_req)}
        explore = session.get(
            GOOGLE_TRENDS_EXPLORE_URL,
            params=explore_params,
            timeout=TRENDS_TIMEOUT,
        )
        # Trends throttles aggressively with 429. One short backoff + retry is
        # usually enough to clear a transient throttle; we do not loop.
        if explore.status_code == 429:
            time.sleep(5)
            explore = session.get(
                GOOGLE_TRENDS_EXPLORE_URL,
                params=explore_params,
                timeout=TRENDS_TIMEOUT,
            )
        sig.fetch_status = explore.status_code
        if explore.status_code != 200:
            sig.fetch_error = f"explore HTTP {explore.status_code}"
            return sig

        explore_data = json.loads(_strip_trends_prefix(explore.text))
        widgets = explore_data.get("widgets", [])
        timeseries_widget = next(
            (w for w in widgets if w.get("id") == "TIMESERIES"), None
        )
        if not timeseries_widget:
            sig.fetch_error = "no TIMESERIES widget in explore response"
            return sig

        token = timeseries_widget.get("token", "")
        widget_req = timeseries_widget.get("request", {})

        # Politeness delay between the two required requests.
        if TRENDS_INTER_REQUEST_DELAY > 0:
            time.sleep(TRENDS_INTER_REQUEST_DELAY)

        # Step 2: multiline → timeline datapoints
        multiline = session.get(
            GOOGLE_TRENDS_MULTILINE_URL,
            params={
                "hl": "en-US",
                "tz": "0",
                "req": json.dumps(widget_req),
                "token": token,
            },
            timeout=TRENDS_TIMEOUT,
        )
        if multiline.status_code != 200:
            sig.fetch_error = f"multiline HTTP {multiline.status_code}"
            return sig

        payload = json.loads(_strip_trends_prefix(multiline.text))
        timeline = payload.get("default", {}).get("timelineData", [])
        values: List[float] = []
        for point in timeline:
            vals = point.get("value", [])
            if vals:
                values.append(vals[0])

        sig.num_points = len(values)
        (
            sig.avg_interest_3m,
            sig.latest_interest,
            sig.peak_interest,
            sig.trend_direction,
        ) = _derive_trend_from_timeline(values)

        sig.fetch_ok = sig.num_points > 0
        if not sig.fetch_ok:
            sig.fetch_error = "empty timeline"

    except (requests.RequestException, json.JSONDecodeError, KeyError, ValueError) as e:
        sig.fetch_ok = False
        sig.fetch_error = str(e)

    return sig


# ── Layer 3: Perplexity Sonar ─────────────────────────────────────────────────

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
    as "no sonar data" and falls back to earlier layers + LLM scoring.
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
    etsy_index: EtsyIndexSignals,
    trends: Optional[TrendSignals],
    sonar: Optional[SonarObservedSignals],
) -> tuple:
    """Compute rank_proxy and label from observed data (marketplace-first).

    Priority:
    1. Sonar etsy_result_count → log10 normalized 0-100 (+bestseller, +reviews>200)
    2. Trends avg_interest_3m  → scaled 0-85 (+rising, -declining)
    3. Etsy index market pages → rubric 0-75 (market_pages*15 cap; items*5 cap)
    4. Bing responded, no Etsy → 15.0 weak_signal
    5. Nothing observed        → None / no_real_signal_available

    rank_proxy is normalized to 0-100 where higher = stronger demand signal.
    This is the same scale as opportunity_score so it can be compared across
    historical snapshots.
    """
    # ── Priority 1: Sonar result count ────────────────────────────────────────
    if sonar and sonar.fetch_ok and sonar.etsy_result_count > 0:
        count = sonar.etsy_result_count
        # log scale: log10(count) / log10(100_000) * 100
        normalized = min(100.0, (math.log10(max(1, count)) / 5.0) * 100)

        if sonar.bestseller_count > 0:
            normalized = min(100.0, normalized + 5)
        if sonar.avg_review_count > 200:
            normalized = min(100.0, normalized + 5)

        label = (
            f"sonar_etsy_result_count_{count}_normalized_log10"
            f"{'+bestseller' if sonar.bestseller_count > 0 else ''}"
            f"{'+reviews_gt200' if sonar.avg_review_count > 200 else ''}"
        )
        return round(normalized, 1), label

    # ── Priority 2: Google Trends average interest ────────────────────────────
    if trends and trends.fetch_ok and trends.avg_interest_3m > 0:
        # Google interest is 0-100; scale into 0-85 to leave headroom for sonar.
        normalized = min(85.0, (trends.avg_interest_3m / 100.0) * 85.0)
        if trends.trend_direction == "rising":
            normalized = min(85.0, normalized + 5)
        elif trends.trend_direction == "declining":
            normalized = max(0.0, normalized - 5)
        label = (
            f"google_trends_avg_interest_3m_{trends.avg_interest_3m}"
            f"_{trends.trend_direction}"
        )
        return round(normalized, 1), label

    # ── Priority 3: Etsy index rubric ─────────────────────────────────────────
    if etsy_index and etsy_index.fetch_ok and etsy_index.etsy_items_count > 0:
        market_component = min(45.0, etsy_index.etsy_market_pages * 15.0)
        items_component  = min(30.0, etsy_index.etsy_items_count * 5.0)
        score = min(75.0, market_component + items_component)
        label = (
            f"etsy_index_market_{etsy_index.etsy_market_pages}"
            f"_items_{etsy_index.etsy_items_count}"
        )
        return round(score, 1), label

    # ── Priority 4: Bing responded but Etsy absent → weak signal ──────────────
    if (
        etsy_index and etsy_index.fetch_ok
        and etsy_index.total_rss_items > 0
        and etsy_index.etsy_items_count == 0
    ):
        return 15.0, "etsy_index_no_results_weak_signal"

    # ── Priority 5: nothing observed ──────────────────────────────────────────
    return None, "no_real_signal_available"


# ── Main entry point ──────────────────────────────────────────────────────────

def capture_marketplace_signals(
    keyword: str,
    product_type: str,
    audience: str = "",
) -> MarketplaceSignals:
    """Capture real marketplace signals for a keyword/product_type.

    Layer 1 (Etsy index) and Layer 2 (Google Trends) always run — no key needed.
    Layer 3 (Sonar) runs if OPENROUTER_API_KEY is set.
    Derives rank_proxy from the best available observed data.
    """
    ms = MarketplaceSignals(keyword=keyword, product_type=product_type)

    # Layer 1: Etsy index probe (always)
    print(f"[MarketplaceSignals] Fetching Etsy index for {keyword!r}/{product_type}")
    ms.etsy_index = fetch_etsy_index_signals(keyword, product_type)

    # Layer 2: Google Trends (always)
    print(f"[MarketplaceSignals] Fetching Google Trends for {keyword!r}")
    ms.trends = fetch_trend_signals(keyword)

    # Layer 3: Sonar (when key available)
    if OPENROUTER_API_KEY:
        print(f"[MarketplaceSignals] Fetching Sonar signals for {keyword!r}/{product_type}")
        ms.sonar = fetch_sonar_signals(keyword, product_type, audience)
    else:
        ms.sonar = SonarObservedSignals(
            keyword=keyword,
            fetch_ok=False,
            fetch_error="OPENROUTER_API_KEY not set",
        )

    # Derive rank proxy (marketplace-first priority)
    ms.rank_proxy_value, ms.rank_proxy_label = _derive_rank_proxy(
        ms.etsy_index, ms.trends, ms.sonar
    )

    # Mark whether we got any real external signals
    ms.has_real_signals = bool(
        (ms.etsy_index and ms.etsy_index.fetch_ok and ms.etsy_index.etsy_items_count > 0)
        or (ms.trends and ms.trends.fetch_ok and ms.trends.avg_interest_3m > 0)
        or (ms.sonar and ms.sonar.fetch_ok)
    )

    return ms


def build_evidence_summary(ms: MarketplaceSignals) -> str:
    """Return a concise plaintext evidence summary for the scoring LLM prompt.

    This is the bridge between observed facts and the synthesis/rationale LLM.
    """
    lines = [f"=== Observed Marketplace Evidence for '{ms.keyword}' ({ms.product_type}) ==="]

    # ── Layer 1: Etsy index ───────────────────────────────────────────────────
    ei = ms.etsy_index
    if ei and ei.fetch_ok:
        lines.append("\n[Layer 1 — Etsy Index Probe (Bing RSS site:etsy.com)]")
        lines.append(f"  Etsy results in Bing index: {ei.etsy_items_count}")
        lines.append(f"  Etsy /market/ pages found: {ei.etsy_market_pages}  (indicates active niche category)")
        lines.append(f"  Etsy /listing/ pages found: {ei.etsy_listing_urls}")
        lines.append(f"  Bestseller mentions in snippets: {ei.bestseller_snippet_mentions}")
        if ei.autocomplete_suggestions:
            lines.append(f"  Autocomplete completions ({ei.autocomplete_count}): {ei.autocomplete_suggestions[:6]}")
        if ei.prices_observed:
            lines.append(
                f"  Prices from snippets: min=${ei.price_min:.2f} "
                f"median=${ei.price_median:.2f} max=${ei.price_max:.2f}"
            )
        if ei.etsy_snippets:
            lines.append("  Etsy snippet samples:")
            for s in ei.etsy_snippets[:3]:
                lines.append(f"    • {s['title'][:60]}: {s['snippet'][:100]}")
        if ei.amazon_present:
            lines.append("  Amazon also present (competition signal)")
        lines.append(f"  Competitor domains observed: {ei.competitor_domains[:5]}")
    else:
        lines.append(f"\n[Layer 1 — Etsy Index] fetch failed: {ei.fetch_error if ei else 'not run'}")

    # ── Layer 2: Google Trends ────────────────────────────────────────────────
    tr = ms.trends
    if tr and tr.fetch_ok:
        lines.append("\n[Layer 2 — Google Trends (interest over time)]")
        lines.append(f"  Avg interest (3m): {tr.avg_interest_3m}  (0-100 relative scale)")
        lines.append(f"  Latest interest: {tr.latest_interest}  Peak: {tr.peak_interest}")
        lines.append(f"  Trend direction: {tr.trend_direction}")
        if tr.rising_related:
            lines.append(f"  Rising related queries: {tr.rising_related[:5]}")
    elif tr:
        lines.append(f"\n[Layer 2 — Google Trends] not available: {tr.fetch_error}")

    # ── Layer 3: Sonar ────────────────────────────────────────────────────────
    so = ms.sonar
    if so and so.fetch_ok:
        lines.append("\n[Layer 3 — Perplexity Sonar (live Etsy search)]")
        lines.append(f"  Etsy result count observed: {so.etsy_result_count}")
        if so.price_min >= 0:
            lines.append(
                f"  Price range observed: ${so.price_min:.2f} – "
                f"${so.price_median:.2f} – ${so.price_max:.2f}"
            )
        lines.append(f"  Bestseller-badged listings seen: {so.bestseller_count}")
        lines.append(f"  Avg review count (top 5): {so.avg_review_count}")
        lines.append(f"  Avg rating (top 5): {so.avg_rating}")
        if so.demand_signals_observed:
            lines.append(f"  Demand signals: {'; '.join(so.demand_signals_observed[:5])}")
        if so.competition_signals_observed:
            lines.append(f"  Competition signals: {'; '.join(so.competition_signals_observed[:5])}")
        lines.append(f"  Sonar data confidence: {so.model_data_confidence}")
        if so.observation_notes:
            lines.append(f"  Notes: {so.observation_notes}")
    elif so:
        lines.append(f"\n[Layer 3 — Perplexity Sonar] not available: {so.fetch_error}")

    lines.append("\n[Derived Rank Proxy]")
    lines.append(f"  rank_proxy: {ms.rank_proxy_value}  ({ms.rank_proxy_label})")
    lines.append(f"  has_real_signals: {ms.has_real_signals}")

    return "\n".join(lines)
