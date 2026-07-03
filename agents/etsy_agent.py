import json

from db import SessionLocal
from models import Task, Event
from bus import publish_event
from task_utils import update_task_status
from listing_utils import create_listing_draft


# Default sale price per product_type. Keyed by lowercased product_type so a
# non-apparel product (e.g. stickers) never inherits t-shirt pricing.
PRICE_DEFAULTS = {
    "stickers": 4.99,
    "sticker": 4.99,
    "tshirt": 24.99,
    "t-shirt": 24.99,
    "tee": 24.99,
    "mug": 17.99,
    "mugs": 17.99,
    "poster": 14.99,
    "hoodie": 39.99,
}
DEFAULT_PRICE = 12.99
MAX_TAGS = 13


def _latest_event_payload(db, task_id, event_type):
    event = (
        db.query(Event)
        .filter(Event.task_id == task_id, Event.event_type == event_type)
        .order_by(Event.id.desc())
        .first()
    )
    if not event or not event.payload:
        return {}
    try:
        return json.loads(event.payload)
    except (ValueError, TypeError):
        return {}


def _price_for(product_type):
    return PRICE_DEFAULTS.get(product_type.strip().lower(), DEFAULT_PRICE)


def _build_tags(niche, keywords, product_type):
    tags = []
    for candidate in [product_type, niche, *keywords]:
        if not candidate:
            continue
        tag = str(candidate).strip().lower()
        if tag and tag not in tags:
            tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags


def handle_listing_draft(event):
    payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload

    task_id = payload.get("task_id") or event.task_id
    asset_id = payload.get("asset_id")
    product_type = payload.get("product_type")
    if not product_type:
        raise ValueError(
            f"listing.draft.requested event for task {task_id} is missing product_type — "
            "a listing draft cannot be generated without it."
        )

    db = SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        try:
            task_payload = json.loads(task.payload) if task and task.payload else {}
        except (ValueError, TypeError):
            task_payload = {}

        research = _latest_event_payload(db, task_id, "research.completed")
        design = _latest_event_payload(db, task_id, "design.completed")

        niche = (
            task_payload.get("niche")
            or research.get("query")
            or task_payload.get("query")
            or product_type
        )
        keywords = research.get("top_keywords") or task_payload.get("keywords") or []
        recommended = research.get("recommended_option") or {}
        concept = design.get("selected_concept") or recommended.get("name") or niche
        audience = design.get("audience") or research.get("audience") or ""
        color_palette = design.get("color_palette") or []
        color = color_palette[0] if color_palette else "neutral"

        keyword_phrase = ", ".join(keywords[:3]) if keywords else concept
        title = f"{product_type.title()} | {niche} — {keyword_phrase}"

        tags = _build_tags(niche, keywords, product_type)
        tags_json = json.dumps(tags)

        description_parts = [
            f"{concept} {product_type} designed for {audience}." if audience
            else f"{concept} {product_type}.",
            f"Inspired by {niche}." if niche else "",
            f"Featuring {keyword_phrase}." if keyword_phrase else "",
            "Printed on demand and ready to ship — this is a draft listing for review before publishing.",
        ]
        description = " ".join(p for p in description_parts if p).strip()

        price = _price_for(product_type)
        mockup_notes = f"Use {product_type} mockup with {color} background"

        draft = create_listing_draft(
            db=db,
            task_id=task_id,
            asset_id=asset_id,
            product_type=product_type,
            title=title,
            tags_json=tags_json,
            description=description,
            price=price,
            mockup_notes=mockup_notes,
        )
        draft_id = draft.id
    finally:
        db.close()

    update_task_status(task_id, "listing_draft_created")

    print(f"[Etsy Agent] Created listing draft {draft_id} for task {task_id}")

    publish_event(
        event_type="listing.draft.created",
        source_agent="etsy_agent",
        payload={
            "task_id": task_id,
            "asset_id": asset_id,
            "draft_id": draft_id,
            "product_type": product_type,
            "title": title,
            "price": price,
        },
        task_id=task_id,
    )

    return draft_id
