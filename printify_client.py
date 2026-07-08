"""
printify_client.py — Minimal Printify API client for Hermes MVP.

Scope: authentication, store discovery, blueprint/provider/variant lookup,
product creation, publishing, and fulfillment order creation (on-hold, never
sent to production by this client).
Out of scope: sending orders to production, webhooks.

Usage:
    from printify_client import get_shop_id, get_blueprints, get_print_providers, get_variants
"""

import logging
import requests
from config import PRINTIFY_API_KEY, PRINTIFY_SHOP_ID

logger = logging.getLogger(__name__)

BASE_URL = "https://api.printify.com/v1"

# ── Standard t-shirt blueprint IDs ───────────────────────────────────────────
# These IDs are accurate as of Printify's current catalog.
# Blueprint 12  = Unisex Jersey Short Sleeve Tee (Bella+Canvas 3001) — most popular POD tee
# Blueprint 145 = Unisex Heavy Cotton Tee (Gildan 5000) — budget-friendly alternative
# TODO: run scripts/validate_printify.py on first live run to confirm these match
#       the names returned by get_blueprint(id) for your account.
TSHIRT_BLUEPRINT_IDS = [12, 145]

# Preferred print provider for Bella+Canvas 3001: Monster Digital (99).
# Fallback: Printify Choice (1).
# TODO: verify provider availability on your account via get_print_providers(12).
PREFERRED_PROVIDER_ID = 99

# ── Exceptions ────────────────────────────────────────────────────────────────

class PrintifyConfigError(Exception):
    """Raised when required Printify config (API key) is missing."""

class PrintifyAPIError(Exception):
    """Raised on non-2xx Printify API responses. Includes status code + body."""
    def __init__(self, status_code: int, body: str, url: str = ""):
        self.status_code = status_code
        self.body = body
        self.url = url
        super().__init__(f"Printify API error {status_code} at {url}: {body[:200]}")

# ── Module-level shop cache ───────────────────────────────────────────────────
_cached_shop_id: str | None = None

# ── Internal helpers ──────────────────────────────────────────────────────────

def _headers() -> dict:
    """Return Printify auth headers. Raises PrintifyConfigError if API key missing."""
    if not PRINTIFY_API_KEY:
        raise PrintifyConfigError(
            "PRINTIFY_API_KEY is not set. Add it to your .env file."
        )
    return {
        "Authorization": f"Bearer {PRINTIFY_API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": "ShiftStudio-Hermes/1.0",
    }


def _get(path: str) -> dict | list:
    """GET {BASE_URL}{path}. Logs URL + status. Raises PrintifyAPIError on error."""
    url = f"{BASE_URL}{path}"
    resp = requests.get(url, headers=_headers(), timeout=15)
    logger.debug("[printify] GET %s → %s", url, resp.status_code)
    if not resp.ok:
        raise PrintifyAPIError(resp.status_code, resp.text, url)
    return resp.json()

# ── Public API ────────────────────────────────────────────────────────────────

def get_shops() -> list[dict]:
    """GET /v1/shops.json — return list of shops connected to this API key."""
    return _get("/shops.json")


def get_shop_id() -> str:
    """
    Return the Printify shop/store id for this account.

    Resolution order:
    1. Module-level cache (avoid repeat API calls in the same process).
    2. PRINTIFY_SHOP_ID env var (explicit override).
    3. Auto-discovery: call /shops.json and assert exactly one shop is returned.

    Raises ValueError if zero or multiple shops are found without an explicit override.
    """
    global _cached_shop_id

    if _cached_shop_id:
        return _cached_shop_id

    if PRINTIFY_SHOP_ID:
        _cached_shop_id = PRINTIFY_SHOP_ID
        logger.debug("[printify] using PRINTIFY_SHOP_ID from env: %s", _cached_shop_id)
        return _cached_shop_id

    shops = get_shops()
    if len(shops) == 0:
        raise ValueError(
            "Printify returned zero shops. Connect a store at printify.com/app/shops."
        )
    if len(shops) > 1:
        ids = [f"{s['id']} ({s.get('title', '?')})" for s in shops]
        raise ValueError(
            f"Multiple Printify shops found: {ids}. "
            "Set PRINTIFY_SHOP_ID in your .env to select one."
        )

    _cached_shop_id = str(shops[0]["id"])
    logger.debug(
        "[printify] auto-selected shop: %s (%s)",
        _cached_shop_id,
        shops[0].get("title", "?"),
    )
    return _cached_shop_id


def get_blueprints() -> list[dict]:
    """GET /v1/catalog/blueprints.json — return full blueprint catalog list."""
    return _get("/catalog/blueprints.json")


def get_blueprint(blueprint_id: int) -> dict:
    """GET /v1/catalog/blueprints/{blueprint_id}.json — return single blueprint detail."""
    return _get(f"/catalog/blueprints/{blueprint_id}.json")


def get_print_providers(blueprint_id: int) -> list[dict]:
    """GET /v1/catalog/blueprints/{blueprint_id}/print_providers.json"""
    return _get(f"/catalog/blueprints/{blueprint_id}/print_providers.json")


def get_variants(blueprint_id: int, print_provider_id: int) -> list[dict]:
    """GET /v1/catalog/blueprints/{blueprint_id}/print_providers/{print_provider_id}/variants.json"""
    return _get(
        f"/catalog/blueprints/{blueprint_id}"
        f"/print_providers/{print_provider_id}/variants.json"
    )


def _post(path: str, body: dict) -> dict:
    """POST {BASE_URL}{path} with JSON body. Logs URL + status. Raises PrintifyAPIError on error."""
    url = f"{BASE_URL}{path}"
    resp = requests.post(url, headers=_headers(), json=body, timeout=30)
    logger.debug("[printify] POST %s → %s", url, resp.status_code)
    if not resp.ok:
        raise PrintifyAPIError(resp.status_code, resp.text, url)
    return resp.json()


def upload_image(file_name: str, image_path: str) -> dict:
    """
    Upload a local image file to Printify's image library.

    POST /v1/uploads/images.json
    Returns the full Printify image object including 'id' (used as src in product print areas).

    Raises FileNotFoundError if image_path does not exist.
    Raises PrintifyAPIError on API failure.
    """
    import base64

    path = __import__("pathlib").Path(image_path)
    if not path.exists():
        raise FileNotFoundError(f"[printify] Image file not found: {image_path}")

    raw = path.read_bytes()
    encoded = base64.b64encode(raw).decode("utf-8")

    # Determine content type from extension
    ext = path.suffix.lower()
    mime = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(ext, "image/png")

    body = {
        "file_name": file_name,
        "contents": encoded,
    }

    logger.debug("[printify] uploading image: %s (%s bytes)", file_name, len(raw))
    result = _post("/uploads/images.json", body)
    logger.debug("[printify] image uploaded, id=%s", result.get("id"))
    return result


def create_product(
    shop_id: str,
    title: str,
    description: str,
    blueprint_id: int,
    print_provider_id: int,
    image_src_id: str,
    variant_ids: list[int],
    tags: list[str] | None = None,
) -> dict:
    """
    Create a Printify product draft.

    POST /v1/shops/{shop_id}/products.json

    Parameters
    ----------
    shop_id           Printify shop/store id (string).
    title             Product title (from listing draft).
    description       Product description (from listing draft).
    blueprint_id      Blueprint id (e.g. 12 for Bella+Canvas 3001).
    print_provider_id Print provider id (e.g. 99 for Printify Choice).
    image_src_id      Printify image library id returned by upload_image().
    variant_ids       List of variant ids to include (from get_variants()).
    tags              Optional list of tag strings.

    Returns the full Printify product object including 'id'.
    """
    body = {
        "title": title,
        "description": description,
        "blueprint_id": blueprint_id,
        "print_provider_id": print_provider_id,
        "variants": [{"id": vid, "price": 2499, "is_enabled": True} for vid in variant_ids],
        "print_areas": [
            {
                "variant_ids": variant_ids,
                "placeholders": [
                    {
                        "position": "front",
                        "images": [
                            {
                                "id": image_src_id,
                                "x": 0.5,
                                "y": 0.5,
                                "scale": 1.0,
                                "angle": 0,
                            }
                        ],
                    }
                ],
            }
        ],
    }
    if tags:
        body["tags"] = tags[:13]  # Printify max 13 tags

    result = _post(f"/shops/{shop_id}/products.json", body)
    logger.debug("[printify] product created, id=%s", result.get("id"))
    return result


def get_product(shop_id: str, product_id: str) -> dict:
    """
    GET /v1/shops/{shop_id}/products/{product_id}.json

    Returns the full Printify product object, including its `variants` list
    (each with `id` and `is_enabled`). Used at order time to resolve a valid,
    enabled variant id for a fulfillment line item.
    """
    return _get(f"/shops/{shop_id}/products/{product_id}.json")


def extract_etsy_listing_id(product: dict) -> str | None:
    """
    Pull the real Etsy listing id out of a Printify product object.

    After a product is published to a connected Etsy store, Printify records the
    sales-channel reference on the product's `external` field. Depending on the
    account/API version this is either a single object or a list of objects,
    each shaped like:
        {"id": "<etsy_listing_id>", "handle": "https://www.etsy.com/listing/<id>/..."}

    `id` is the Etsy listing id we need to map an inbound sale back to a Hermes
    listing. If `id` is absent we fall back to parsing it out of the Etsy
    `handle` URL (.../listing/<id>/...). Returns None if nothing usable is found
    (e.g. Printify has not finished pushing the listing to Etsy yet).
    """
    external = product.get("external")
    if not external:
        return None
    candidates = external if isinstance(external, list) else [external]
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        ext_id = entry.get("id")
        if ext_id not in (None, ""):
            return str(ext_id)
        handle = entry.get("handle") or ""
        marker = "/listing/"
        if marker in handle:
            tail = handle.split(marker, 1)[1]
            listing_id = tail.split("/", 1)[0].split("?", 1)[0].strip()
            if listing_id.isdigit():
                return listing_id
    return None


def create_order(
    shop_id: str,
    external_id: str,
    line_items: list[dict],
    address_to: dict,
    shipping_method: int = 1,
    send_shipping_notification: bool = False,
) -> dict:
    """
    Create a Printify fulfillment order.

    POST /v1/shops/{shop_id}/orders.json

    Parameters
    ----------
    shop_id                     Printify shop/store id (string).
    external_id                 Our own order id (we use the Etsy receipt id) —
                                Printify treats this as the external reference.
    line_items                  List of {"product_id", "variant_id", "quantity"}.
    address_to                  Shipping address dict (Printify's `address_to` shape).
    shipping_method             1 = standard (Printify default).
    send_shipping_notification  Leave False during testing.

    SAFETY / TEST MODE (important)
    ------------------------------
    This endpoint creates the order in Printify in an *on-hold* state. It does
    NOT charge or send the order to production. Production is only started by a
    SEPARATE call to POST /v1/shops/{shop_id}/orders/{order_id}/send_to_production.json,
    which this client intentionally does NOT implement. Therefore creating an
    order here is the safest testable mode: nothing is printed or shipped until
    a human (or a later, deliberate step) sends it to production. Keeping the
    Printify shop on manual order approval provides a second safeguard.

    Returns the API response dict (includes the created order `id`).
    Raises PrintifyAPIError on non-2xx.
    """
    body = {
        "external_id": external_id,
        "label": external_id,
        "line_items": line_items,
        "shipping_method": shipping_method,
        "send_shipping_notification": send_shipping_notification,
        "address_to": address_to,
    }
    result = _post(f"/shops/{shop_id}/orders.json", body)
    logger.debug(
        "[printify] order created (on-hold, NOT sent to production): "
        "external_id=%s order_id=%s shop=%s",
        external_id,
        result.get("id"),
        shop_id,
    )
    return result


def publish_product(shop_id: str, product_id: str) -> dict:
    """
    Publish a Printify product draft to all connected sales channels
    (e.g. the connected Etsy store).

    POST /v1/shops/{shop_id}/products/{product_id}/publish.json

    Payload tells Printify to push title, description, images, and variants
    to the connected channel with the current product data.

    Returns the API response dict.
    Raises PrintifyAPIError on non-2xx.

    Scope note:
    - This call publishes to Printify-connected sales channels only.
    - It does NOT trigger Etsy order fulfillment.
    - Etsy order fulfillment via Printify happens separately when a sale occurs.
    """
    body = {
        "title": True,
        "description": True,
        "images": True,
        "variants": True,
        "tags": True,
    }
    result = _post(
        f"/shops/{shop_id}/products/{product_id}/publish.json",
        body,
    )
    logger.debug(
        "[printify] published product %s to sales channels in shop %s",
        product_id,
        shop_id,
    )
    return result
