"""tests/test_etsy_sale_fulfillment.py
========================================
Focused tests for the Etsy sale -> Printify fulfillment stage.

What is covered
---------------
1. A paid Etsy receipt maps to the right task/listing/product and emits
   etsy.sale_received + creates exactly one printify_orders row.
2. Idempotency: re-injecting the SAME receipt_id does NOT create a second
   Printify order (neither a second row nor a second printify.order_created).
3. Unpaid receipts are ignored (no order row, no event).
4. The full intake -> orchestrator -> handle_printify_order path creates the
   Printify order in dry-run (no live API), reaching status=submitted.
5. Seeded orders are unmistakably marked origin='seeded_test'.

Run with:
    python tests/test_etsy_sale_fulfillment.py
or:
    pytest tests/test_etsy_sale_fulfillment.py -v
"""

import json
import os
import sys

# ── path setup ────────────────────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Isolated in-memory DB — never touches the real shiftstudio.db.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")
# Force dry-run behavior in the order handler regardless of local env.
os.environ.pop("PRINTIFY_API_KEY", None)

from db import engine, SessionLocal
from models import Base, Task, EtsyListing, PrintifyProduct, PrintifyOrder, Event
from init_db import init_db
from bus import get_pending_events
from orchestrator import process_pending_events
from agents.etsy_order_agent import intake_etsy_sale, SEEDED_ORIGIN

Base.metadata.create_all(bind=engine)


# ── fixtures ────────────────────────────────────────────────────────────────

def _reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _make_target(listing_id="ETSY-LISTING-1", product_id="PROD-1"):
    """Create a task + printify product + published etsy listing to sell."""
    db = SessionLocal()
    try:
        task = Task(task_type="product_pipeline", status="etsy_listing_created",
                    payload=json.dumps({"product_type": "stickers"}))
        db.add(task)
        db.commit()
        db.refresh(task)

        db.add(PrintifyProduct(
            task_id=task.id,
            printify_product_id=product_id,
            printify_shop_id="SHOP-1",
            blueprint_id=12,
            print_provider_id=99,
            title="Test Product",
            status="draft",
            raw_response_json=json.dumps({
                "id": product_id,
                "variants": [
                    {"id": 5001, "is_enabled": True, "title": "Black / M"},
                    {"id": 5002, "is_enabled": False, "title": "White / S"},
                ],
            }),
        ))
        db.add(EtsyListing(
            task_id=task.id,
            printify_product_id=product_id,
            printify_shop_id="SHOP-1",
            etsy_listing_id=listing_id,
            status="published",
            title="Test Listing",
        ))
        db.commit()
        return task.id
    finally:
        db.close()


def _receipt(receipt_id, listing_id="ETSY-LISTING-1", qty=1, paid=True):
    return {
        "receipt_id": receipt_id,
        "is_paid": paid,
        "status": "paid" if paid else "open",
        "shop_id": "SHOP-1",
        "transactions": [
            {"transaction_id": f"T-{receipt_id}", "listing_id": listing_id, "quantity": qty}
        ],
        "address_to": {"first_name": "SEEDED", "last_name": "TEST", "country": "US",
                       "region": "CA", "address1": "1 Test Way", "city": "Testville", "zip": "00000"},
    }


def _drain_orchestrator():
    for _ in range(6):
        if not get_pending_events():
            break
        process_pending_events()


def _orders(db, receipt_id):
    return db.query(PrintifyOrder).filter(PrintifyOrder.etsy_receipt_id == str(receipt_id)).all()


def _events(db, task_id, event_type):
    return db.query(Event).filter(Event.task_id == task_id, Event.event_type == event_type).all()


# ── tests ───────────────────────────────────────────────────────────────────

def test_paid_receipt_maps_and_creates_one_order():
    _reset_db()
    task_id = _make_target()
    result = intake_etsy_sale(_receipt("R100"), origin=SEEDED_ORIGIN, dry_run=True)
    assert result["status"] == "received", result
    assert result["task_id"] == task_id
    assert result["line_items"][0]["product_id"] == "PROD-1"
    assert result["line_items"][0]["variant_id"] == 5001  # enabled variant resolved

    db = SessionLocal()
    try:
        assert len(_orders(db, "R100")) == 1
        assert len(_events(db, task_id, "etsy.sale_received")) == 1
    finally:
        db.close()
    print("  ✓ test_paid_receipt_maps_and_creates_one_order")


def test_full_flow_creates_printify_order_dry_run():
    _reset_db()
    task_id = _make_target()
    intake_etsy_sale(_receipt("R200"), origin=SEEDED_ORIGIN, dry_run=True)
    _drain_orchestrator()

    db = SessionLocal()
    try:
        rows = _orders(db, "R200")
        assert len(rows) == 1
        row = rows[0]
        assert row.status == "submitted", row.status
        assert row.printify_order_id and row.printify_order_id.startswith("SEEDED-DRYRUN-")
        assert row.origin == SEEDED_ORIGIN
        assert len(_events(db, task_id, "printify.order_created")) == 1
        task = db.query(Task).filter(Task.id == task_id).first()
        assert task.status == "printify_order_created", task.status
    finally:
        db.close()
    print("  ✓ test_full_flow_creates_printify_order_dry_run")


def test_idempotent_duplicate_receipt():
    _reset_db()
    task_id = _make_target()
    intake_etsy_sale(_receipt("R300"), origin=SEEDED_ORIGIN, dry_run=True)
    _drain_orchestrator()
    # Second identical order-paid event for the same receipt.
    second = intake_etsy_sale(_receipt("R300"), origin=SEEDED_ORIGIN, dry_run=True)
    _drain_orchestrator()

    assert second["status"] == "duplicate", second
    db = SessionLocal()
    try:
        assert len(_orders(db, "R300")) == 1, "duplicate receipt created a second order row"
        # Only one fulfillment + one sale event from the first (deduped) intake.
        assert len(_events(db, task_id, "printify.order_created")) == 1
        assert len(_events(db, task_id, "etsy.sale_received")) == 1
    finally:
        db.close()
    print("  ✓ test_idempotent_duplicate_receipt")


def test_unpaid_receipt_ignored():
    _reset_db()
    _make_target()
    result = intake_etsy_sale(_receipt("R400", paid=False), origin=SEEDED_ORIGIN, dry_run=True)
    assert result["status"] == "ignored_unpaid", result
    db = SessionLocal()
    try:
        assert len(_orders(db, "R400")) == 0
    finally:
        db.close()
    print("  ✓ test_unpaid_receipt_ignored")


def test_unmapped_listing_fails_gracefully():
    _reset_db()
    task_id = _make_target(listing_id="ETSY-LISTING-1")
    # Sale references a listing id we never created — no mapping.
    intake_etsy_sale(_receipt("R500", listing_id="UNKNOWN-999"), origin=SEEDED_ORIGIN, dry_run=True)
    _drain_orchestrator()
    db = SessionLocal()
    try:
        rows = _orders(db, "R500")
        assert len(rows) == 1
        assert rows[0].status == "failed", rows[0].status
        # A failure event was emitted (task_id is None here, so query broadly).
        failed = db.query(Event).filter(Event.event_type == "printify.order_failed").all()
        assert len(failed) == 1
    finally:
        db.close()
    print("  ✓ test_unmapped_listing_fails_gracefully")


if __name__ == "__main__":
    tests = [
        test_paid_receipt_maps_and_creates_one_order,
        test_full_flow_creates_printify_order_dry_run,
        test_idempotent_duplicate_receipt,
        test_unpaid_receipt_ignored,
        test_unmapped_listing_fails_gracefully,
    ]
    print(f"\nRunning {len(tests)} etsy-sale-fulfillment tests...\n")
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ✗ {t.__name__}: {e}")
    print(f"\n{passed} passed, {failed} failed\n")
    sys.exit(1 if failed else 0)
