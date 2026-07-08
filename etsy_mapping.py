"""
etsy_mapping.py — Resolve/backfill real Etsy listing ids for Hermes listings.

Why this module exists
----------------------
PR #9 shipped the post-sale contract but a real inbound Etsy sale could not map
home: `etsy_listings.etsy_listing_id` is NULL in practice because Printify's
`publish` endpoint returns a success status, NOT the Etsy listing id. Without
that id, `agents/etsy_order_agent.intake_etsy_sale()` cannot match a receipt's
`transactions[].listing_id` to a Hermes listing/product/task.

How it is resolved WITHOUT new Etsy auth
----------------------------------------
Hermes already holds Printify credentials. After Printify publishes a product to
the connected Etsy store, Printify records the Etsy listing reference on the
product's `external` field. We fetch the product via the EXISTING Printify
client (`get_product`) and read the Etsy listing id from `external` (see
`printify_client.extract_etsy_listing_id`). This yields the *real* Etsy listing
id — the exact value a live receipt's `transactions[].listing_id` carries — so
the primary mapping path in `intake_etsy_sale` works for real orders.

This deliberately avoids inventing a full Etsy OAuth product-lookup integration
just for mapping: it reuses Printify auth Hermes already has.

Timing note
-----------
Printify populates `external` only once the listing actually lands on Etsy,
which can lag the publish call. So resolution is best-effort at publish time and
is *also* run as a sweep (`backfill_etsy_listing_ids`) — the live poller calls
this each cycle before processing receipts, and it can be run standalone:

    python etsy_mapping.py            # one backfill sweep over NULL rows
"""

import logging

from db import SessionLocal
from models import EtsyListing
from printify_client import (
    PrintifyAPIError,
    PrintifyConfigError,
    extract_etsy_listing_id,
    get_product,
)

logger = logging.getLogger(__name__)


def resolve_etsy_listing_id(printify_shop_id, printify_product_id):
    """
    Fetch the real Etsy listing id for a published Printify product.

    Makes one live Printify GET (reusing Hermes' existing Printify credentials)
    and returns the Etsy listing id string, or None if it cannot be resolved
    (product not yet pushed to Etsy, missing credentials, or API error). Never
    raises — callers treat None as "try again next sweep".
    """
    if not printify_shop_id or not printify_product_id:
        return None
    try:
        product = get_product(str(printify_shop_id), str(printify_product_id))
    except (PrintifyAPIError, PrintifyConfigError) as exc:
        logger.warning(
            "[etsy_mapping] could not fetch Printify product %s (shop %s): %s",
            printify_product_id, printify_shop_id, exc,
        )
        return None
    return extract_etsy_listing_id(product)


def backfill_one(db, listing_row):
    """
    Resolve + persist the Etsy listing id for a single EtsyListing row.

    Returns the resolved id (str) on success, or None if it could not be
    resolved this pass. Only touches rows whose etsy_listing_id is still NULL;
    an already-populated id is returned unchanged.
    """
    if listing_row.etsy_listing_id:
        return listing_row.etsy_listing_id

    resolved = resolve_etsy_listing_id(
        listing_row.printify_shop_id, listing_row.printify_product_id
    )
    if not resolved:
        return None

    listing_row.etsy_listing_id = resolved
    db.commit()
    logger.info(
        "[etsy_mapping] backfilled etsy_listings id=%s "
        "(printify_product_id=%s) -> etsy_listing_id=%s",
        listing_row.id, listing_row.printify_product_id, resolved,
    )
    print(
        f"[Etsy Mapping] resolved real Etsy listing id {resolved} for "
        f"printify_product_id={listing_row.printify_product_id} "
        f"(etsy_listings row {listing_row.id})"
    )
    return resolved


def backfill_etsy_listing_ids(db=None):
    """
    Sweep published EtsyListing rows with a NULL etsy_listing_id and resolve
    each via Printify's stored external listing reference.

    Idempotent and cheap: rows that already have an id are skipped by the query;
    rows that still can't resolve are left NULL for the next sweep. Returns the
    number of rows newly backfilled this pass.
    """
    own_session = db is None
    if own_session:
        db = SessionLocal()
    try:
        rows = (
            db.query(EtsyListing)
            .filter(
                EtsyListing.status == "published",
                EtsyListing.etsy_listing_id.is_(None),
            )
            .order_by(EtsyListing.id.asc())
            .all()
        )
        resolved_count = 0
        for row in rows:
            if backfill_one(db, row):
                resolved_count += 1
        if rows:
            logger.info(
                "[etsy_mapping] backfill sweep: %d/%d NULL listing ids resolved",
                resolved_count, len(rows),
            )
        return resolved_count
    finally:
        if own_session:
            db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    n = backfill_etsy_listing_ids()
    print(f"[Etsy Mapping] backfill complete — {n} listing id(s) resolved.")
