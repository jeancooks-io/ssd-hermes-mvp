"""
agents/etsy_order_agent.py — Hermes Etsy paid-order (sale) intake agent.

This is the entry point for the post-sale stage of the architecture:

    design approved -> Printify product draft -> Etsy listing
        -> Etsy sale  (THIS MODULE)  -> Printify order fulfillment

`intake_etsy_sale()` accepts an Etsy Open API v3 *receipt* payload — the same
shape an Etsy `receipt`/order-paid webhook delivers — validates that the order
is paid, maps each sale line item back to the Hermes task / Etsy listing /
Printify product that produced it, records a `printify_orders` row, and emits
`etsy.sale_received` so the orchestrator can drive Printify fulfillment.

It is deliberately transport-agnostic: a real Etsy webhook receiver, a receipt
polling job, or the synthetic seed script (seed_etsy_sale.py) all call this one
function. Only the caller changes; the mapping/idempotency/event contract is
identical for real and seeded orders.

Idempotency
-----------
Keyed on the Etsy `receipt_id`. If a `printify_orders` row already exists for a
receipt, intake logs and returns without emitting a second `etsy.sale_received`
event — so a duplicated order-paid event can never create two Printify orders.

Seeded vs. real
---------------
`origin` is threaded through onto the `printify_orders` row and the emitted
event payload. Seeded orders carry origin='seeded_test'; real ones 'live'.
"""

import json
import logging

from bus import publish_event
from db import SessionLocal
from models import EtsyListing, PrintifyOrder, PrintifyProduct
from task_utils import update_task_status

logger = logging.getLogger(__name__)

SEEDED_ORIGIN = "seeded_test"
LIVE_ORIGIN = "live"


class EtsySaleIntakeError(Exception):
    """Raised for a malformed/unusable Etsy receipt payload."""


def _is_paid(receipt: dict) -> bool:
    """
    Return True if the Etsy receipt represents a paid order.

    Etsy's v3 receipt exposes both an `is_paid` boolean and a `status` string.
    We accept either signal so we work across payload variants.
    """
    if receipt.get("is_paid") is True:
        return True
    status = str(receipt.get("status") or "").strip().lower()
    return status in {"paid", "completed", "payment received"}


def _resolve_listing_row(db, listing_id, hermes_task_id=None):
    """
    Map an Etsy sale line item back to the EtsyListing row Hermes created.

    Resolution order:
      1. Primary (real-webhook path): match EtsyListing.etsy_listing_id to the
         sale's listing_id. This is how a genuine Etsy order maps home.
      2. Fallback (seeded convenience): if the payload carries an explicit
         hermes_task_id, match the latest published EtsyListing for that task.

    Returns an EtsyListing row or None.
    """
    if listing_id is not None:
        row = (
            db.query(EtsyListing)
            .filter(EtsyListing.etsy_listing_id == str(listing_id))
            .order_by(EtsyListing.id.desc())
            .first()
        )
        if row:
            return row

    if hermes_task_id is not None:
        return (
            db.query(EtsyListing)
            .filter(EtsyListing.task_id == hermes_task_id)
            .order_by(EtsyListing.id.desc())
            .first()
        )

    return None


def _enabled_variant_id_from_product(printify_product_row):
    """
    Resolve a valid, enabled Printify variant id for the fulfillment line item
    WITHOUT a live API call, by reading the stored create_product response.

    The printify_products.raw_response_json captured at product-creation time
    contains the full product incl. its `variants` (each with id + is_enabled).
    Returns the first enabled variant id, or None if it can't be determined
    from stored data (caller may then fall back to a live product fetch).
    """
    if not printify_product_row or not printify_product_row.raw_response_json:
        return None
    try:
        product = json.loads(printify_product_row.raw_response_json)
    except (ValueError, TypeError):
        return None
    variants = product.get("variants") or []
    for v in variants:
        if v.get("is_enabled") and v.get("id") is not None:
            return v["id"]
    # No explicitly-enabled variant — fall back to the first variant with an id.
    for v in variants:
        if v.get("id") is not None:
            return v["id"]
    return None


def _build_line_items(db, transactions, hermes_task_id=None):
    """
    Turn Etsy transactions[] into resolved Printify line items + linkage info.

    Returns a tuple (line_items, linkage, unmapped) where:
      line_items : list of {"product_id", "variant_id", "quantity"} for Printify
      linkage    : dict with task_id / etsy_listing_id / printify_product_id /
                   printify_shop_id from the FIRST successfully mapped line item
      unmapped   : list of listing_ids that could not be mapped (for reporting)
    """
    line_items = []
    linkage = {}
    unmapped = []

    for txn in transactions:
        listing_id = txn.get("listing_id")
        quantity = int(txn.get("quantity") or 1)

        etsy_row = _resolve_listing_row(db, listing_id, hermes_task_id)
        if not etsy_row:
            unmapped.append(listing_id)
            continue

        pp_row = (
            db.query(PrintifyProduct)
            .filter(PrintifyProduct.printify_product_id == etsy_row.printify_product_id)
            .order_by(PrintifyProduct.id.desc())
            .first()
        )

        # A caller may supply an explicit variant id (seeded tests do this);
        # otherwise resolve one from the stored product response.
        variant_id = txn.get("printify_variant_id")
        if variant_id is None:
            variant_id = _enabled_variant_id_from_product(pp_row)

        line_items.append(
            {
                "product_id": etsy_row.printify_product_id,
                "variant_id": variant_id,
                "quantity": quantity,
            }
        )

        if not linkage:
            linkage = {
                "task_id": etsy_row.task_id,
                "etsy_listing_id": str(listing_id) if listing_id is not None else None,
                "printify_product_id": etsy_row.printify_product_id,
                "printify_shop_id": etsy_row.printify_shop_id,
            }

    return line_items, linkage, unmapped


def intake_etsy_sale(receipt_payload, origin=LIVE_ORIGIN, dry_run=False):
    """
    Intake a single Etsy paid-order (receipt) and kick off Printify fulfillment.

    Parameters
    ----------
    receipt_payload : dict
        Etsy Open API v3 receipt shape:
          {
            "receipt_id": <int|str>,
            "is_paid": true,              # or "status": "paid"/"completed"
            "shop_id": <int|str>,
            "transactions": [
              {"transaction_id": .., "listing_id": .., "quantity": 1, ...},
              ...
            ],
            # optional buyer shipping address fields (Etsy shape)
          }
        May also carry "hermes_task_id" (seeded convenience) and, per
        transaction, "printify_variant_id" (seeded convenience).
    origin : "live" | "seeded_test"
    dry_run : bool
        Threaded onto the emitted event so the Printify order handler skips the
        live POST and synthesizes a response (used by the offline seed path).

    Returns a dict describing the outcome (for callers/tests). Never raises for
    an already-seen receipt; returns {"status": "duplicate", ...} instead.
    """
    if not isinstance(receipt_payload, dict):
        raise EtsySaleIntakeError("receipt_payload must be a dict")

    receipt_id = receipt_payload.get("receipt_id")
    if receipt_id in (None, ""):
        raise EtsySaleIntakeError("receipt_payload is missing receipt_id")
    receipt_id = str(receipt_id)

    if not _is_paid(receipt_payload):
        logger.info(
            "[etsy_order_agent] receipt %s is not paid — ignoring (status=%s is_paid=%s)",
            receipt_id,
            receipt_payload.get("status"),
            receipt_payload.get("is_paid"),
        )
        return {"status": "ignored_unpaid", "receipt_id": receipt_id}

    transactions = receipt_payload.get("transactions") or []
    if not transactions:
        raise EtsySaleIntakeError(f"receipt {receipt_id} has no transactions[]")

    hermes_task_id = receipt_payload.get("hermes_task_id")

    db = SessionLocal()
    try:
        # ── Idempotency check (application-level; DB unique constraint backs it up) ──
        existing = (
            db.query(PrintifyOrder)
            .filter(PrintifyOrder.etsy_receipt_id == receipt_id)
            .first()
        )
        if existing:
            logger.info(
                "[etsy_order_agent] DUPLICATE etsy receipt %s — existing "
                "printify_orders row id=%s status=%s. Not creating a second order.",
                receipt_id,
                existing.id,
                existing.status,
            )
            print(
                f"[Etsy Order Agent] Duplicate receipt {receipt_id} ignored "
                f"(printify_orders id={existing.id}, status={existing.status}). "
                f"Idempotency holds — no second Printify order."
            )
            return {
                "status": "duplicate",
                "receipt_id": receipt_id,
                "printify_order_row_id": existing.id,
            }

        # ── Map sale line items -> Printify products ────────────────────────────
        line_items, linkage, unmapped = _build_line_items(
            db, transactions, hermes_task_id
        )

        task_id = linkage.get("task_id")

        row = PrintifyOrder(
            task_id=task_id,
            etsy_receipt_id=receipt_id,
            etsy_listing_id=linkage.get("etsy_listing_id"),
            printify_product_id=linkage.get("printify_product_id"),
            printify_shop_id=linkage.get("printify_shop_id"),
            quantity=sum(int(li.get("quantity") or 1) for li in line_items) or 1,
            origin=origin,
            status="received",
            line_items_json=json.dumps(line_items),
            raw_receipt_json=json.dumps(receipt_payload),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        row_id = row.id
    finally:
        db.close()

    if task_id is not None:
        update_task_status(task_id, "etsy_sale_received")

    logger.info(
        "[etsy_order_agent] etsy sale received: receipt=%s origin=%s row=%s "
        "task=%s mapped_line_items=%d unmapped=%s",
        receipt_id,
        origin,
        row_id,
        task_id,
        len(line_items),
        unmapped,
    )
    print(
        f"[Etsy Order Agent] Sale received — receipt={receipt_id} origin={origin} "
        f"task={task_id} line_items={len(line_items)} "
        f"printify_orders_row={row_id}"
    )

    # Buyer shipping address — real receipts carry it at the top level; the seed
    # path supplies a clearly-marked TEST address (see seed_etsy_sale.py).
    address_to = receipt_payload.get("address_to") or _address_from_receipt(receipt_payload)

    publish_event(
        event_type="etsy.sale_received",
        source_agent="etsy_order_agent",
        payload={
            "task_id": task_id,
            "receipt_id": receipt_id,
            "origin": origin,
            "dry_run": bool(dry_run),
            "printify_order_row_id": row_id,
            "printify_shop_id": linkage.get("printify_shop_id"),
            "printify_product_id": linkage.get("printify_product_id"),
            "etsy_listing_id": linkage.get("etsy_listing_id"),
            "line_items": line_items,
            "unmapped_listing_ids": unmapped,
            "address_to": address_to,
        },
        task_id=task_id,
    )

    return {
        "status": "received",
        "receipt_id": receipt_id,
        "printify_order_row_id": row_id,
        "task_id": task_id,
        "line_items": line_items,
        "unmapped_listing_ids": unmapped,
    }


def _address_from_receipt(receipt: dict) -> dict:
    """
    Best-effort extraction of Printify `address_to` from a flat Etsy receipt.

    Etsy delivers buyer address as top-level fields (name, first_line, city,
    state, zip, country_iso). We map them onto Printify's address_to shape.
    Missing fields are left empty; the seed path supplies a full TEST address.
    """
    name = (receipt.get("name") or "").strip()
    first = name.split(" ")[0] if name else ""
    last = " ".join(name.split(" ")[1:]) if name and " " in name else ""
    return {
        "first_name": first,
        "last_name": last,
        "email": receipt.get("buyer_email") or "",
        "phone": receipt.get("phone") or "",
        "country": receipt.get("country_iso") or "",
        "region": receipt.get("state") or "",
        "address1": receipt.get("first_line") or "",
        "address2": receipt.get("second_line") or "",
        "city": receipt.get("city") or "",
        "zip": receipt.get("zip") or "",
    }
