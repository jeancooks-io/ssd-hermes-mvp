"""stores.py — storefront registry and run routing.

Hermes can sell through several storefronts at once: multiple Etsy shops and
your own e-commerce sites (Shopify, WooCommerce or a custom site). Each
storefront is registered once as a ``Store`` row. A run (a ``Task``) can be
tied to one store by putting ``store_id`` in its payload; the Printify agent
then creates and publishes the product in that store's Printify shop.

Runs without a ``store_id`` keep the original single-store behavior
(PRINTIFY_SHOP_ID or Printify auto-discovery), so nothing changes for
existing setups.

Functions that take a ``db`` session use it as given; the API passes its own
request-scoped session.
"""

import json

from db import SessionLocal
from models import Event, Store, Task

PLATFORMS = ("etsy", "shopify", "woocommerce", "custom")


class StoreError(ValueError):
    """Raised for an invalid store definition or an unusable store reference."""


# ── Registry ─────────────────────────────────────────────────────────────────

def create_store(db, name, platform, printify_shop_id, etsy_shop_id=None):
    name = (name or "").strip()
    platform = (platform or "").strip().lower()
    printify_shop_id = str(printify_shop_id or "").strip()
    etsy_shop_id = str(etsy_shop_id).strip() if etsy_shop_id not in (None, "") else None

    if not name:
        raise StoreError("Store name is required.")
    if platform not in PLATFORMS:
        raise StoreError(f"Unknown platform '{platform}'. Use one of: {', '.join(PLATFORMS)}.")
    if not printify_shop_id:
        raise StoreError("printify_shop_id is required (the Printify shop connected to this storefront).")
    if etsy_shop_id and platform != "etsy":
        raise StoreError("etsy_shop_id only applies to Etsy stores.")
    if db.query(Store).filter(Store.name == name).first():
        raise StoreError(f"A store named '{name}' already exists.")

    store = Store(
        name=name,
        platform=platform,
        printify_shop_id=printify_shop_id,
        etsy_shop_id=etsy_shop_id,
        active=1,
    )
    db.add(store)
    db.commit()
    db.refresh(store)
    return store


def list_stores(db, active_only=False):
    q = db.query(Store)
    if active_only:
        q = q.filter(Store.active == 1)
    return q.order_by(Store.id.asc()).all()


def get_store(db, store_id):
    return db.query(Store).filter(Store.id == store_id).first()


def set_store_active(db, store_id, active):
    store = get_store(db, store_id)
    if not store:
        raise StoreError(f"Store {store_id} not found.")
    store.active = 1 if active else 0
    db.commit()
    db.refresh(store)
    return store


def store_to_dict(store):
    return {
        "id": store.id,
        "name": store.name,
        "platform": store.platform,
        "printify_shop_id": store.printify_shop_id,
        "etsy_shop_id": store.etsy_shop_id,
        "active": bool(store.active),
    }


# ── Starting runs ────────────────────────────────────────────────────────────

def start_run(db, product_type="t-shirt", query=None, store_id=None):
    """Create a run and queue its pipeline.start event.

    With ``store_id`` the run is tied to that store; without it the run uses
    the default single-store setup. Without ``query`` Hermes discovers a niche
    first; with one it goes straight to research.
    """
    if store_id is not None:
        store = get_store(db, store_id)
        if not store:
            raise StoreError(f"Store {store_id} not found.")
        if not store.active:
            raise StoreError(f"Store {store_id} ('{store.name}') is inactive.")

    payload = {"product_type": product_type}
    if query:
        payload["query"] = query
    if store_id is not None:
        payload["store_id"] = store_id

    task = Task(task_type="product_pipeline", status="pending", payload=json.dumps(payload))
    db.add(task)
    db.commit()
    db.refresh(task)

    # Same row bus.publish_event() writes, kept on this session so the run and
    # its start event are stored together.
    db.add(Event(
        event_type="pipeline.start",
        source_agent="user",
        task_id=task.id,
        payload=json.dumps(payload),
        status="pending",
    ))
    db.commit()
    return task


def start_runs(db, store_ids, product_type="t-shirt", query=None):
    """Start one run per store. Every store is checked before any run starts."""
    if not store_ids:
        raise StoreError("Choose at least one store.")
    unique_ids = list(dict.fromkeys(store_ids))
    for sid in unique_ids:
        store = get_store(db, sid)
        if not store:
            raise StoreError(f"Store {sid} not found.")
        if not store.active:
            raise StoreError(f"Store {sid} ('{store.name}') is inactive.")
    return [start_run(db, product_type=product_type, query=query, store_id=sid) for sid in unique_ids]


# ── Routing helpers used by the pipeline ─────────────────────────────────────

def _task_store_id(task):
    try:
        payload = json.loads(task.payload) if task and task.payload else {}
    except (TypeError, ValueError):
        return None
    return payload.get("store_id") if isinstance(payload, dict) else None


def printify_shop_id_for_task(task_id, db=None):
    """Printify shop for a run's store, or None if the run has no store.

    Raises StoreError if the run names a store that no longer exists or is
    inactive, so a product is never published to the wrong storefront.
    """
    own = db is None
    db = db or SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        store_id = _task_store_id(task)
        if store_id is None:
            return None
        store = get_store(db, store_id)
        if not store:
            raise StoreError(f"Run {task_id} is tied to store {store_id}, which no longer exists.")
        if not store.active:
            raise StoreError(f"Run {task_id} is tied to store {store_id} ('{store.name}'), which is inactive.")
        return store.printify_shop_id
    finally:
        if own:
            db.close()


def etsy_shop_ids_to_poll(db=None):
    """Etsy shop ids of every active registered Etsy store."""
    own = db is None
    db = db or SessionLocal()
    try:
        rows = (
            db.query(Store)
            .filter(Store.platform == "etsy", Store.active == 1, Store.etsy_shop_id.isnot(None))
            .order_by(Store.id.asc())
            .all()
        )
        return [r.etsy_shop_id for r in rows]
    finally:
        if own:
            db.close()
