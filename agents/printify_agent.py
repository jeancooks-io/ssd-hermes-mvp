"""
agents/printify_agent.py — Hermes Printify product creation agent.

Triggered by the orchestrator on listing.approved.

Minimum path:
1. Load the approved listing draft + asset for the task.
2. Upload the design image to Printify's image library.
3. Select a safe default variant set for the target blueprint/provider.
4. Create a Printify product draft via the API.
5. Record the created product id in printify_products.
6. Publish printify.product_created on success, printify.product_failed on failure.

Scope: product draft creation only. No publishing, no Etsy push, no order submission.

Default product assumptions (documented, not hardcoded magic):
  blueprint_id      = 12   (Bella+Canvas 3001 Unisex Jersey Short Sleeve Tee)
  print_provider_id = 99   (Printify Choice)
  variants          = see DEFAULT_VARIANT_IDS below
"""

import json
import logging

from bus import publish_event
from db import SessionLocal
from listing_utils import get_latest_listing_draft_for_task
from models import Asset, PrintifyProduct
from stores import StoreError, printify_shop_id_for_task
from printify_client import (
    PrintifyAPIError,
    PrintifyConfigError,
    create_product,
    get_shop_id,
    get_variants,
    upload_image,
    TSHIRT_BLUEPRINT_IDS,
    PREFERRED_PROVIDER_ID,
)

logger = logging.getLogger(__name__)

# ── Default product config ────────────────────────────────────────────────────
DEFAULT_BLUEPRINT_ID = 12          # Bella+Canvas 3001
DEFAULT_PROVIDER_ID = PREFERRED_PROVIDER_ID   # 99 = Printify Choice

# Maximum variants Printify allows per product draft (API enforced).
# Printify returns error code 8251 if this is exceeded.
PRINTIFY_MAX_VARIANTS = 100

# Target variant count to keep well inside the limit.
# We cap at 50: enough to cover common sizes/colors, small enough to never hit 8251.
VARIANT_CAP = 50


def _get_asset_for_task(db, task_id) -> "Asset | None":
    """Return the most recent Asset row for a task, or None."""
    return (
        db.query(Asset)
        .filter(Asset.task_id == task_id)
        .order_by(Asset.id.desc())
        .first()
    )


# ── Intentional POD variant rule ─────────────────────────────────────────────
# For supported t-shirt blueprints (12, 145) via Printify Choice (provider 99):
# Enable exactly the variants that cover the 5 standard retail sizes (S/M/L/XL/2XL)
# in the 2 highest-converting base colors (Black and White).
# That is a maximum of 10 variants — well inside the 100-variant Printify limit.
#
# Why these sizes: S–2XL covers >95% of POD t-shirt orders. 3XL/4XL have low
# volume and some providers charge a surcharge; they are excluded by default.
# Why Black + White: the two highest-selling unisex POD colorways. Additional
# colors can be added per-listing after the first sale validates the niche.
#
# Product-type limitation (explicit):
# This intentional variant selection is implemented ONLY for t-shirt blueprints
# (blueprint_id in TSHIRT_BLUEPRINT_IDS). Other product types fall back to the
# defensive 50-cap rule and log a warning. Extend this dict when adding new types.

TARGET_SIZES = {"s", "m", "l", "xl", "2xl", "xxl"}     # normalized: lowercase, no spaces
TARGET_COLORS = {"black", "white"}                       # normalized: lowercase


def _normalize(s: str) -> str:
    """Lowercase, strip spaces and hyphens for fuzzy matching variant titles."""
    return s.lower().replace(" ", "").replace("-", "").replace("/", "")


def _select_variants(blueprint_id: int, provider_id: int) -> list[int]:
    """
    Return an intentional, publishable subset of variant ids for the given blueprint/provider.

    For t-shirt blueprints (12, 145):
      Select variants whose title matches (TARGET_SIZES × TARGET_COLORS).
      This gives up to 10 variants: S/M/L/XL/2XL in Black and White.
      If fewer than 2 matches are found (e.g. provider doesn't return color info),
      fall back to the defensive 50-cap rule and log a warning.

    For all other blueprints:
      Fall back to 50-cap rule (API order) and log a warning that intentional
      variant selection is not yet implemented for this product type.

    Raises ValueError if zero variants are available after all filtering.
    """
    logger.info(
        "[printify_agent] fetching variants for blueprint=%s provider=%s",
        blueprint_id,
        provider_id,
    )
    variants_data = get_variants(blueprint_id, provider_id)

    if isinstance(variants_data, dict):
        variants_list = variants_data.get("variants", [])
    else:
        variants_list = variants_data if isinstance(variants_data, list) else []

    available = [v for v in variants_list if v.get("is_available", True)]
    if not available:
        raise ValueError(
            f"No available variants for blueprint {blueprint_id} provider {provider_id}."
        )

    # ── Intentional path: t-shirt blueprints only ──────────────────────────────
    if blueprint_id in TSHIRT_BLUEPRINT_IDS:
        matched = []
        for v in available:
            title = _normalize(v.get("title", ""))
            # Variant title format from Printify: "Black / S", "White / XL", etc.
            # After normalize: "black/s", "white/xl" — check both parts present.
            has_color = any(c in title for c in TARGET_COLORS)
            has_size  = any(
                _normalize(sz) in title
                for sz in TARGET_SIZES
            )
            if has_color and has_size:
                matched.append(v["id"])

        if len(matched) >= 2:
            logger.info(
                "[printify_agent] intentional variant selection (t-shirt): "
                "matched=%d (sizes=%s, colors=%s)",
                len(matched),
                sorted(TARGET_SIZES),
                sorted(TARGET_COLORS),
            )
            return matched

        # Fallback: matching failed (unexpected variant title format)
        logger.warning(
            "[printify_agent] intentional variant matching returned %d results "
            "(expected >=2) for blueprint %d — falling back to 50-cap rule. "
            "Check variant title format in Printify API response.",
            len(matched),
            blueprint_id,
        )

    else:
        logger.warning(
            "[printify_agent] intentional variant selection not implemented for "
            "blueprint %d — using 50-cap fallback. Add to TSHIRT_BLUEPRINT_IDS "
            "or implement a dedicated rule for this product type.",
            blueprint_id,
        )

    # ── Defensive fallback: cap to VARIANT_CAP ─────────────────────────────────
    fallback_ids = [v["id"] for v in available[:VARIANT_CAP]]
    logger.info(
        "[printify_agent] variant fallback: total_available=%d capped_to=%d (limit=%d)",
        len(available),
        len(fallback_ids),
        PRINTIFY_MAX_VARIANTS,
    )
    return fallback_ids


def _record_product(
    db,
    task_id,
    listing_draft_id,
    asset_id,
    shop_id,
    blueprint_id,
    provider_id,
    image_id,
    title,
    printify_id,
    raw_response,
):
    """Insert a PrintifyProduct row. Returns the new row id."""
    row = PrintifyProduct(
        task_id=task_id,
        listing_draft_id=listing_draft_id,
        asset_id=asset_id,
        printify_product_id=printify_id,
        printify_shop_id=str(shop_id),
        blueprint_id=blueprint_id,
        print_provider_id=provider_id,
        printify_image_id=str(image_id) if image_id else None,
        title=title,
        status="draft",
        raw_response_json=json.dumps(raw_response),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row.id


def handle_printify(event):
    """
    Main entry point called by the orchestrator on listing.approved.

    event.task_id  — Hermes task id.
    event.payload  — listing.approved event payload (may carry asset_id, product_type).
    """
    task_id = event.task_id
    logger.info("[printify_agent] handling listing.approved for task %s", task_id)

    db = SessionLocal()
    try:
        # ── 1. Load listing draft ──────────────────────────────────────────────
        draft = get_latest_listing_draft_for_task(db, task_id)
        if not draft:
            raise ValueError(f"No listing draft found for task {task_id}.")

        title = (draft.title or "").strip()
        description = (draft.description or "").strip()
        if not title:
            raise ValueError(f"Listing draft {draft.id} for task {task_id} has no title.")

        # Extract scalar IDs now, while the session is open.
        # These primitives are safe to use after db.close().
        draft_id = draft.id

        # Parse tags from JSON string stored in listing draft
        tags = []
        if draft.tags_json:
            try:
                tags = json.loads(draft.tags_json)
                if not isinstance(tags, list):
                    tags = []
            except (json.JSONDecodeError, TypeError):
                tags = []

        # ── 2. Load asset ──────────────────────────────────────────────────────
        asset = _get_asset_for_task(db, task_id)
        if not asset:
            raise ValueError(f"No asset found for task {task_id}.")
        if not asset.image_path:
            raise ValueError(f"Asset {asset.id} for task {task_id} has no image_path.")

        # Extract scalar IDs/paths now, while the session is open.
        asset_id_val = asset.id
        image_path_val = asset.image_path

        logger.info(
            "[printify_agent] task %s — draft=%s, asset=%s, image=%s",
            task_id,
            draft_id,
            asset_id_val,
            image_path_val,
        )

        # ── 3. Resolve shop + blueprint + provider ─────────────────────────────
        # A run tied to a store publishes to that store's Printify shop;
        # otherwise fall back to the default single-store setup.
        shop_id = printify_shop_id_for_task(task_id) or get_shop_id()
        blueprint_id = DEFAULT_BLUEPRINT_ID
        provider_id = DEFAULT_PROVIDER_ID

        # ── 4. Select variants (capped to VARIANT_CAP, never exceeds PRINTIFY_MAX_VARIANTS) ──
        variant_ids = _select_variants(blueprint_id, provider_id)

        # ── 5. Upload image to Printify library ───────────────────────────────
        import os
        file_name = os.path.basename(image_path_val)
        image_obj = upload_image(file_name, image_path_val)
        image_src_id = image_obj["id"]
        logger.info("[printify_agent] image uploaded: printify_image_id=%s", image_src_id)

        # ── 6. Create Printify product draft ──────────────────────────────────
        product = create_product(
            shop_id=shop_id,
            title=title,
            description=description,
            blueprint_id=blueprint_id,
            print_provider_id=provider_id,
            image_src_id=image_src_id,
            variant_ids=variant_ids,
            tags=tags,
        )

        printify_product_id = product["id"]
        logger.info(
            "[printify_agent] product created: printify_product_id=%s shop=%s",
            printify_product_id,
            shop_id,
        )

        # ── 7. Record in DB ───────────────────────────────────────────────────
        record_id = _record_product(
            db=db,
            task_id=task_id,
            listing_draft_id=draft_id,
            asset_id=asset_id_val,
            shop_id=shop_id,
            blueprint_id=blueprint_id,
            provider_id=provider_id,
            image_id=image_src_id,
            title=title,
            printify_id=printify_product_id,
            raw_response=product,
        )
        logger.info("[printify_agent] recorded in printify_products id=%s", record_id)

    except (ValueError, FileNotFoundError, PrintifyConfigError, PrintifyAPIError) as exc:
        logger.error("[printify_agent] product creation failed for task %s: %s", task_id, exc)
        db.close()
        publish_event(
            event_type="printify.product_failed",
            source_agent="printify_agent",
            payload={
                "task_id": task_id,
                "error": str(exc),
            },
            task_id=task_id,
        )
        return
    except Exception as exc:
        logger.error(
            "[printify_agent] unexpected error for task %s: %s", task_id, exc, exc_info=True
        )
        db.close()
        publish_event(
            event_type="printify.product_failed",
            source_agent="printify_agent",
            payload={"task_id": task_id, "error": str(exc)},
            task_id=task_id,
        )
        return
    finally:
        try:
            db.close()
        except Exception:
            pass

    # ── 8. Publish success event ───────────────────────────────────────────────
    publish_event(
        event_type="printify.product_created",
        source_agent="printify_agent",
        payload={
            "task_id": task_id,
            "printify_product_id": printify_product_id,
            "printify_shop_id": str(shop_id),
            "blueprint_id": blueprint_id,
            "print_provider_id": provider_id,
            "listing_draft_id": draft_id,
            "asset_id": asset_id_val,
            "title": title,
        },
        task_id=task_id,
    )

    print(
        f"[Printify Agent] product draft created — task={task_id} "
        f"printify_id={printify_product_id} shop={shop_id}"
    )


# ── Fulfillment: Etsy sale -> Printify order ─────────────────────────────────

def handle_printify_order(event):
    """
    Create a Printify fulfillment order from an `etsy.sale_received` event.

    Triggered by the orchestrator ONLY on etsy.sale_received — never from
    listing creation or any earlier step. This is the sole place a real
    Printify order is submitted.

    Safety
    ------
    Uses printify_client.create_order(), which creates the order in Printify's
    *on-hold* state and NEVER sends it to production (see create_order docstring).
    When `dry_run` is set (offline/seeded runs) or no PRINTIFY_API_KEY is
    configured, the live POST is skipped and a synthetic response is recorded so
    the flow is fully exercisable without touching Printify.

    Idempotency
    -----------
    Re-checks the printify_orders row: if it already has a printify_order_id /
    status='submitted', it does not submit again. The intake path
    (etsy_order_agent) is the primary idempotency gate (unique receipt id); this
    is the belt-and-suspenders backstop at the fulfillment stage.
    """
    import os
    from bus import publish_event as _publish_event
    from db import SessionLocal as _SessionLocal
    from models import PrintifyOrder
    from config import PRINTIFY_API_KEY
    from printify_client import PrintifyAPIError, PrintifyConfigError, create_order, get_product

    payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
    task_id = payload.get("task_id") or event.task_id
    receipt_id = payload.get("receipt_id")
    row_id = payload.get("printify_order_row_id")
    origin = payload.get("origin", "live")
    dry_run = bool(payload.get("dry_run")) or not PRINTIFY_API_KEY
    line_items = payload.get("line_items") or []
    shop_id = payload.get("printify_shop_id")
    address_to = payload.get("address_to") or {}

    def _fail(reason):
        logger.error(
            "[printify_agent] order creation failed for receipt=%s task=%s: %s",
            receipt_id, task_id, reason,
        )
        db = _SessionLocal()
        try:
            row = db.query(PrintifyOrder).filter(PrintifyOrder.id == row_id).first()
            if row:
                row.status = "failed"
                row.error = str(reason)
                db.commit()
        finally:
            db.close()
        _publish_event(
            event_type="printify.order_failed",
            source_agent="printify_agent",
            payload={
                "task_id": task_id,
                "receipt_id": receipt_id,
                "printify_order_row_id": row_id,
                "origin": origin,
                "error": str(reason),
            },
            task_id=task_id,
        )

    # ── Idempotency backstop ────────────────────────────────────────────────
    db = _SessionLocal()
    try:
        row = db.query(PrintifyOrder).filter(PrintifyOrder.id == row_id).first()
        if row is None:
            db.close()
            return _fail(f"printify_orders row id={row_id} not found")
        if row.status == "submitted" and row.printify_order_id:
            logger.info(
                "[printify_agent] receipt %s already fulfilled "
                "(printify_order_id=%s) — skipping duplicate order.",
                receipt_id, row.printify_order_id,
            )
            db.close()
            return
    finally:
        try:
            db.close()
        except Exception:
            pass

    # ── Validate we have something to fulfill ───────────────────────────────
    usable = [li for li in line_items if li.get("product_id") and li.get("variant_id") is not None]
    if not usable:
        return _fail(
            f"no usable line items for receipt {receipt_id} "
            f"(unmapped listing ids: {payload.get('unmapped_listing_ids')})"
        )

    # ── Resolve any missing variant ids via a live product fetch ────────────
    if not dry_run:
        for li in usable:
            if li.get("variant_id") is None:
                try:
                    product = get_product(shop_id, li["product_id"])
                    enabled = [v for v in product.get("variants", []) if v.get("is_enabled")]
                    if enabled:
                        li["variant_id"] = enabled[0]["id"]
                except (PrintifyAPIError, PrintifyConfigError) as exc:
                    return _fail(f"variant resolution failed: {exc}")

    # ── Create the order (or synthesize in dry-run) ─────────────────────────
    external_id = f"etsy-{receipt_id}"
    try:
        if dry_run:
            response = {
                "id": f"SEEDED-DRYRUN-{receipt_id}",
                "dry_run": True,
                "note": "Synthetic Printify order response — no live API call made.",
                "line_items": usable,
            }
            logger.info(
                "[printify_agent] DRY-RUN order for receipt=%s (no live Printify call). "
                "synthetic printify_order_id=%s",
                receipt_id, response["id"],
            )
        else:
            response = create_order(
                shop_id=shop_id,
                external_id=external_id,
                line_items=usable,
                address_to=address_to,
            )
    except (PrintifyAPIError, PrintifyConfigError) as exc:
        return _fail(f"Printify create_order failed: {exc}")
    except Exception as exc:  # noqa: BLE001 — record any unexpected error on the row
        return _fail(f"unexpected error during order creation: {exc}")

    printify_order_id = str(response.get("id")) if response.get("id") is not None else None

    db = _SessionLocal()
    try:
        row = db.query(PrintifyOrder).filter(PrintifyOrder.id == row_id).first()
        if row:
            row.printify_order_id = printify_order_id
            row.status = "submitted"
            row.raw_response_json = json.dumps(response)
            db.commit()
    finally:
        db.close()

    logger.info(
        "[printify_agent] Printify order created (on-hold) — receipt=%s "
        "printify_order_id=%s origin=%s dry_run=%s",
        receipt_id, printify_order_id, origin, dry_run,
    )
    print(
        f"[Printify Agent] fulfillment order created — receipt={receipt_id} "
        f"printify_order_id={printify_order_id} origin={origin} dry_run={dry_run} "
        f"(ON-HOLD, not sent to production)"
    )

    _publish_event(
        event_type="printify.order_created",
        source_agent="printify_agent",
        payload={
            "task_id": task_id,
            "receipt_id": receipt_id,
            "printify_order_row_id": row_id,
            "printify_order_id": printify_order_id,
            "printify_shop_id": shop_id,
            "origin": origin,
            "dry_run": dry_run,
            "line_items": usable,
        },
        task_id=task_id,
    )
