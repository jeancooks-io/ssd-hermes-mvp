"""
etsy_client.py — Minimal read-only Etsy Open API v3 client for Hermes.

Scope (intentionally tiny)
--------------------------
Fetching paid receipts (orders) so the live poller can drive fulfillment:
    GET /v3/application/shops/{shop_id}/receipts?was_paid=true

Out of scope: the OAuth authorization/refresh flow, writes, listing management.
Hermes does NOT implement Etsy's 3-legged OAuth here. It reads an already-issued
OAuth2 access token (and the app keystring) from the environment. Acquiring and
refreshing that token is an operator step on the VPS — this keeps the live-trigger
change small and avoids standing up a full Etsy integration under time pressure.

Auth headers required by Etsy v3:
    x-api-key: <ETSY_API_KEY>            (the app keystring)
    Authorization: Bearer <ETSY_ACCESS_TOKEN>

If either credential is missing, get_paid_receipts() raises EtsyConfigError so
callers (the poller) can cleanly no-op — the seeded/dry-run path never needs it.
"""

import logging

import requests

from config import ETSY_ACCESS_TOKEN, ETSY_API_KEY

logger = logging.getLogger(__name__)

BASE_URL = "https://openapi.etsy.com/v3/application"


class EtsyConfigError(Exception):
    """Raised when required Etsy credentials (api key / access token) are missing."""


class EtsyAPIError(Exception):
    """Raised on non-2xx Etsy API responses. Includes status code + body."""

    def __init__(self, status_code: int, body: str, url: str = ""):
        self.status_code = status_code
        self.body = body
        self.url = url
        super().__init__(f"Etsy API error {status_code} at {url}: {body[:200]}")


def credentials_present() -> bool:
    """True only if both the app keystring and an access token are configured."""
    return bool(ETSY_API_KEY and ETSY_ACCESS_TOKEN)


def _headers() -> dict:
    if not credentials_present():
        raise EtsyConfigError(
            "Etsy credentials missing. Set ETSY_API_KEY and ETSY_ACCESS_TOKEN "
            "(and ETSY_SHOP_ID) to enable the live receipt poller."
        )
    return {
        "x-api-key": ETSY_API_KEY,
        "Authorization": f"Bearer {ETSY_ACCESS_TOKEN}",
        "User-Agent": "ShiftStudio-Hermes/1.0",
    }


def _get(path: str, params: dict | None = None) -> dict:
    url = f"{BASE_URL}{path}"
    resp = requests.get(url, headers=_headers(), params=params or {}, timeout=20)
    logger.debug("[etsy] GET %s → %s", url, resp.status_code)
    if not resp.ok:
        raise EtsyAPIError(resp.status_code, resp.text, url)
    return resp.json()


def get_paid_receipts(
    shop_id,
    min_created: int | None = None,
    limit: int = 50,
) -> list[dict]:
    """
    Return paid, not-yet-shipped receipts for a shop, oldest first.

    GET /v3/application/shops/{shop_id}/receipts

    Parameters
    ----------
    shop_id      Numeric Etsy shop id.
    min_created  Optional Unix timestamp; only receipts created at/after this
                 are returned (used as the poller watermark so we don't refetch
                 the whole history each cycle).
    limit        Page size (Etsy max 100).

    Each result is a full Etsy v3 receipt object, including `receipt_id`,
    `is_paid`/`status`, buyer/shipping address fields, and `transactions[]`
    (each with `listing_id`, `quantity`, `sku`, ...). This is exactly the shape
    `agents.etsy_order_agent.intake_etsy_sale` consumes.

    Raises EtsyConfigError if credentials are missing, EtsyAPIError on API error.
    """
    params = {
        "was_paid": "true",
        "was_shipped": "false",
        "limit": limit,
        "sort_on": "created",
        "sort_order": "asc",
    }
    if min_created is not None:
        params["min_created"] = int(min_created)

    data = _get(f"/shops/{shop_id}/receipts", params=params)
    results = data.get("results")
    return results if isinstance(results, list) else []
