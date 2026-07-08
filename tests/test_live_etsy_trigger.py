"""tests/test_live_etsy_trigger.py
====================================
Tests for the LIVE trigger added on top of PR #9:

1. printify_client.extract_etsy_listing_id parses the Etsy listing id from a
   Printify product's `external` field (dict form, list form, handle-URL
   fallback, and the not-yet-published None case).
2. etsy_mapping.backfill_etsy_listing_ids resolves NULL listing ids via the
   Printify product lookup (mocked — no network).
3. The receipt poller feeds a real-shaped Etsy receipt through the SAME PR #9
   intake path (origin='live'), creates exactly one on-hold Printify order,
   advances its watermark, and is idempotent on re-poll (mocked Etsy API).
4. With no Etsy credentials the poller is a safe no-op.

No live network calls: the Printify and Etsy clients are monkeypatched.

Run with:
    python tests/test_live_etsy_trigger.py
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")
os.environ.pop("PRINTIFY_API_KEY", None)  # force dry-run order creation

from db import engine, SessionLocal
from models import Base, Task, EtsyListing, PrintifyProduct, PrintifyOrder, Event, Setting
from agents.etsy_order_agent import LIVE_ORIGIN

import printify_client
import etsy_mapping
import etsy_receipt_poller

Base.metadata.create_all(bind=engine)


def _reset_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def _make_target(listing_id="700111222", product_id="PROD-LIVE-1"):
    db = SessionLocal()
    try:
        task = Task(task_type="product_pipeline", status="etsy_listing_created",
                    payload=json.dumps({"product_type": "stickers"}))
        db.add(task)
        db.commit()
        db.refresh(task)
        db.add(PrintifyProduct(
            task_id=task.id, printify_product_id=product_id, printify_shop_id="SHOP-1",
            blueprint_id=12, print_provider_id=99, title="Live Product", status="draft",
            raw_response_json=json.dumps({"id": product_id, "variants": [
                {"id": 6001, "is_enabled": True, "title": "Black / M"}]}),
        ))
        db.add(EtsyListing(
            task_id=task.id, printify_product_id=product_id, printify_shop_id="SHOP-1",
            etsy_listing_id=listing_id, status="published", title="Live Listing",
        ))
        db.commit()
        return task.id
    finally:
        db.close()


def _live_receipt(receipt_id, listing_id="700111222", created_ts=1000, paid=True):
    return {
        "receipt_id": receipt_id,
        "is_paid": paid,
        "status": "Paid" if paid else "Open",
        "shop_id": "SHOP-1",
        "created_timestamp": created_ts,
        "name": "Real Buyer",
        "first_line": "12 Main St",
        "city": "Portland",
        "state": "OR",
        "zip": "97201",
        "country_iso": "US",
        "transactions": [
            {"transaction_id": f"T-{receipt_id}", "listing_id": listing_id, "quantity": 1, "sku": "SKU-1"}
        ],
    }


# ── 1. extract_etsy_listing_id ────────────────────────────────────────────────

def test_extract_listing_id_variants():
    assert printify_client.extract_etsy_listing_id({"external": {"id": "123"}}) == "123"
    assert printify_client.extract_etsy_listing_id({"external": [{"id": 456}]}) == "456"
    assert printify_client.extract_etsy_listing_id(
        {"external": [{"handle": "https://www.etsy.com/listing/789/foo?ref=x"}]}
    ) == "789"
    assert printify_client.extract_etsy_listing_id({"external": []}) is None
    assert printify_client.extract_etsy_listing_id({}) is None
    print("  ✓ test_extract_listing_id_variants")


# ── 2. backfill NULL listing ids via Printify lookup ─────────────────────────

def test_backfill_resolves_null_listing_id():
    _reset_db()
    db = SessionLocal()
    try:
        task = Task(task_type="product_pipeline", status="etsy_listing_created")
        db.add(task); db.commit(); db.refresh(task)
        db.add(EtsyListing(task_id=task.id, printify_product_id="PP-9",
                           printify_shop_id="SHOP-1", etsy_listing_id=None,
                           status="published", title="Needs id"))
        db.commit()
    finally:
        db.close()

    calls = {}
    def fake_get_product(shop_id, product_id):
        calls["args"] = (shop_id, product_id)
        return {"id": product_id, "external": [{"id": "555000"}]}
    orig = etsy_mapping.get_product
    etsy_mapping.get_product = fake_get_product
    try:
        n = etsy_mapping.backfill_etsy_listing_ids()
    finally:
        etsy_mapping.get_product = orig

    assert n == 1, n
    assert calls["args"] == ("SHOP-1", "PP-9")
    db = SessionLocal()
    try:
        row = db.query(EtsyListing).filter(EtsyListing.printify_product_id == "PP-9").first()
        assert row.etsy_listing_id == "555000", row.etsy_listing_id
    finally:
        db.close()
    print("  ✓ test_backfill_resolves_null_listing_id")


# ── 3. poller drives live intake, is idempotent, advances watermark ──────────

def _patch_etsy(receipts):
    """Patch the poller's Etsy surface to return `receipts` with creds present."""
    etsy_receipt_poller.credentials_present = lambda: True
    etsy_receipt_poller.get_paid_receipts = lambda shop_id, min_created=None, limit=50: [
        r for r in receipts if min_created is None or r.get("created_timestamp", 0) >= min_created
    ]


def test_poller_live_intake_idempotent_and_watermark():
    _reset_db()
    task_id = _make_target(listing_id="700111222")

    saved_creds = etsy_receipt_poller.credentials_present
    saved_get = etsy_receipt_poller.get_paid_receipts
    _patch_etsy([_live_receipt("R900", listing_id="700111222", created_ts=1700)])
    try:
        res1 = etsy_receipt_poller.poll_once(shop_id="SHOP-1", run_backfill=False)
        res2 = etsy_receipt_poller.poll_once(shop_id="SHOP-1", run_backfill=False)  # re-poll
    finally:
        etsy_receipt_poller.credentials_present = saved_creds
        etsy_receipt_poller.get_paid_receipts = saved_get

    assert res1["status"] == "ok" and res1["processed"] == 1, res1
    db = SessionLocal()
    try:
        rows = db.query(PrintifyOrder).filter(PrintifyOrder.etsy_receipt_id == "R900").all()
        assert len(rows) == 1, f"idempotency broken: {len(rows)} order rows"
        row = rows[0]
        assert row.origin == LIVE_ORIGIN, row.origin
        assert row.status == "submitted", row.status
        assert row.printify_order_id and row.printify_order_id.startswith("SEEDED-DRYRUN-")
        # exactly one sale + one order-created event
        assert len(db.query(Event).filter(Event.event_type == "etsy.sale_received").all()) == 1
        assert len(db.query(Event).filter(Event.event_type == "printify.order_created").all()) == 1
        wm = db.query(Setting).filter(Setting.key == etsy_receipt_poller.WATERMARK_KEY).first()
        assert wm and int(wm.value) == 1700, wm.value if wm else None
    finally:
        db.close()
    print("  ✓ test_poller_live_intake_idempotent_and_watermark")


# ── 4. no credentials -> safe no-op ──────────────────────────────────────────

def test_poller_no_credentials_noop():
    _reset_db()
    saved = etsy_receipt_poller.credentials_present
    etsy_receipt_poller.credentials_present = lambda: False
    try:
        res = etsy_receipt_poller.poll_once(shop_id="SHOP-1")
    finally:
        etsy_receipt_poller.credentials_present = saved
    assert res["status"] == "no_credentials", res
    assert res["processed"] == 0
    print("  ✓ test_poller_no_credentials_noop")


if __name__ == "__main__":
    tests = [
        test_extract_listing_id_variants,
        test_backfill_resolves_null_listing_id,
        test_poller_live_intake_idempotent_and_watermark,
        test_poller_no_credentials_noop,
    ]
    print(f"\nRunning {len(tests)} live-trigger tests...\n")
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
