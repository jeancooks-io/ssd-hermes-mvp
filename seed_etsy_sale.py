#!/usr/bin/env python3
"""
seed_etsy_sale.py — Synthetic Etsy paid-order (sale) injector for Hermes.
=========================================================================
Feeds a clearly-labeled, well-formed *fake* Etsy receipt through the SAME
intake path a real Etsy order-paid webhook would use
(agents.etsy_order_agent.intake_etsy_sale) so the full post-sale flow

    Etsy listing -> Etsy sale -> Printify order fulfillment

can be validated today, without a real buyer purchase.

Everything created by this script is unmistakably synthetic:
  - PrintifyOrder rows carry origin='seeded_test'
  - the buyer/shipping address is a labeled TEST address (name "SEEDED TEST — DO NOT SHIP")
  - the emitted event payload carries origin='seeded_test'
  - by default no live Printify call is made (dry-run); pass --live-printify to POST

Usage
-----
# Fully self-contained smoke test (no DB rows, no credentials needed):
    python seed_etsy_sale.py --bootstrap --twice

# Against a REAL existing task that already reached etsy_listing_created:
    python seed_etsy_sale.py --task-id 42

# Actually submit the order to Printify (on-hold, NOT sent to production):
    python seed_etsy_sale.py --task-id 42 --live-printify

Flags
-----
  --task-id N       Use an existing task's Etsy listing as the sale target.
  --bootstrap       Create synthetic upstream rows (task + printify product +
                    etsy listing), all seeded-marked, then sell against them.
                    Requires no external services — runnable today.
  --receipt-id R    Force a specific Etsy receipt id (default: time-based).
  --twice           Run intake twice with the same receipt to prove idempotency
                    (the second run must NOT create a second Printify order).
  --live-printify   Make the real Printify create_order call (default: dry-run).
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

from dotenv import load_dotenv
load_dotenv(override=True)

from db import SessionLocal
from init_db import init_db
from models import Task, EtsyListing, PrintifyProduct, PrintifyOrder
from agents.etsy_order_agent import intake_etsy_sale, SEEDED_ORIGIN
from orchestrator import process_pending_events

# A shipping address that can never be mistaken for a real buyer.
SEEDED_ADDRESS = {
    "first_name": "SEEDED",
    "last_name": "TEST — DO NOT SHIP",
    "email": "seeded-test@example.invalid",
    "phone": "0000000000",
    "country": "US",
    "region": "CA",
    "address1": "1 Seeded Test Way",
    "address2": "Synthetic Order — Hermes QA",
    "city": "Testville",
    "zip": "00000",
}


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def bootstrap_seeded_target(db):
    """Create synthetic task + printify product + etsy listing rows (seeded).

    Returns (task_id, etsy_listing_id, printify_product_id).
    """
    stamp = int(time.time())
    task = Task(
        task_type="product_pipeline",
        status="etsy_listing_created",
        payload=json.dumps({"product_type": "stickers", "origin": SEEDED_ORIGIN,
                             "note": "SEEDED synthetic task for etsy-sale fulfillment test"}),
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    printify_product_id = f"SEEDED-PROD-{stamp}"
    shop_id = "SEEDED-SHOP"
    # raw_response_json mirrors a real create_product response enough for the
    # order agent to resolve an enabled variant id without a live API call.
    pp = PrintifyProduct(
        task_id=task.id,
        listing_draft_id=None,
        asset_id=None,
        printify_product_id=printify_product_id,
        printify_shop_id=shop_id,
        blueprint_id=12,
        print_provider_id=99,
        title="[SEEDED] Test Product",
        status="draft",
        raw_response_json=json.dumps({
            "id": printify_product_id,
            "variants": [
                {"id": 900001, "is_enabled": True, "title": "Black / M"},
                {"id": 900002, "is_enabled": False, "title": "White / S"},
            ],
        }),
    )
    db.add(pp)

    etsy_listing_id = f"SEEDED-LISTING-{stamp}"
    el = EtsyListing(
        task_id=task.id,
        printify_product_id=printify_product_id,
        printify_shop_id=shop_id,
        listing_draft_id=None,
        etsy_listing_id=etsy_listing_id,
        status="published",
        title="[SEEDED] Test Listing",
    )
    db.add(el)
    db.commit()
    return task.id, etsy_listing_id, printify_product_id


def resolve_existing_target(db, task_id):
    """Find the latest published Etsy listing for an existing task.

    If the row's etsy_listing_id is NULL (Printify's publish endpoint does not
    return it), backfill a SEEDED synthetic listing id so mapping-by-listing_id
    is exercised exactly as a real webhook would exercise it. Prints a clear
    note that a real deployment must backfill the true Etsy listing id.
    """
    el = (
        db.query(EtsyListing)
        .filter(EtsyListing.task_id == task_id)
        .order_by(EtsyListing.id.desc())
        .first()
    )
    if not el:
        print(f"  ERROR: no etsy_listings row for task {task_id}. "
              f"Run the pre-sale flow to etsy_listing_created first.")
        sys.exit(2)

    if not el.etsy_listing_id:
        synthetic = f"SEEDED-LISTING-task{task_id}-{int(time.time())}"
        el.etsy_listing_id = synthetic
        db.commit()
        print(f"  NOTE: etsy_listings.etsy_listing_id was NULL; backfilled with "
              f"SEEDED value '{synthetic}' so the sale can map home.")
        print(f"        In production, backfill the REAL Etsy listing id instead "
              f"(see report section 8).")
    return el.task_id, el.etsy_listing_id, el.printify_product_id


def build_receipt(receipt_id, etsy_listing_id, quantity=1):
    """Construct a well-formed synthetic Etsy Open API v3 receipt payload."""
    return {
        "receipt_id": receipt_id,
        "is_paid": True,
        "status": "paid",
        "shop_id": "SEEDED-SHOP",
        "buyer_email": SEEDED_ADDRESS["email"],
        "name": f'{SEEDED_ADDRESS["first_name"]} {SEEDED_ADDRESS["last_name"]}',
        "created_timestamp": _now_iso(),
        "seeded_test": True,
        "transactions": [
            {
                "transaction_id": f"SEEDED-TXN-{receipt_id}",
                "listing_id": etsy_listing_id,
                "quantity": quantity,
                "variations": [{"formatted_name": "Size", "formatted_value": "M"}],
            }
        ],
        # Printify address_to (buyer) — clearly a TEST address.
        "address_to": SEEDED_ADDRESS,
    }


def order_row_count(db, receipt_id):
    return (
        db.query(PrintifyOrder)
        .filter(PrintifyOrder.etsy_receipt_id == str(receipt_id))
        .count()
    )


def main():
    ap = argparse.ArgumentParser(description="Inject a synthetic Etsy paid order into Hermes.")
    ap.add_argument("--task-id", type=int, default=None)
    ap.add_argument("--bootstrap", action="store_true")
    ap.add_argument("--receipt-id", type=str, default=None)
    ap.add_argument("--twice", action="store_true", help="Prove idempotency by re-injecting the same receipt.")
    ap.add_argument("--live-printify", action="store_true", help="Make the real Printify create_order call.")
    args = ap.parse_args()

    if not args.bootstrap and args.task_id is None:
        ap.error("provide either --task-id N or --bootstrap")

    dry_run = not args.live_printify

    print("=" * 64)
    print("SEEDED ETSY SALE → PRINTIFY FULFILLMENT (synthetic, non-buyer order)")
    print("=" * 64)
    print(f"  mode        : {'bootstrap' if args.bootstrap else f'existing task {args.task_id}'}")
    print(f"  printify    : {'DRY-RUN (no live call)' if dry_run else 'LIVE create_order (on-hold)'}")

    init_db()

    db = SessionLocal()
    try:
        if args.bootstrap:
            task_id, etsy_listing_id, printify_product_id = bootstrap_seeded_target(db)
            print(f"  bootstrapped: task={task_id} etsy_listing_id={etsy_listing_id} "
                  f"printify_product_id={printify_product_id}")
        else:
            task_id, etsy_listing_id, printify_product_id = resolve_existing_target(db, args.task_id)
            print(f"  target      : task={task_id} etsy_listing_id={etsy_listing_id} "
                  f"printify_product_id={printify_product_id}")
    finally:
        db.close()

    receipt_id = args.receipt_id or f"9{int(time.time())}"
    receipt = build_receipt(receipt_id, etsy_listing_id)
    print(f"  receipt_id  : {receipt_id}")

    def _run_intake(label):
        print(f"\n--- intake ({label}) ---")
        result = intake_etsy_sale(receipt, origin=SEEDED_ORIGIN, dry_run=dry_run)
        print(f"  intake result: {result.get('status')}")
        # Drive orchestrator: etsy.sale_received -> printify.order_created/failed
        for _ in range(6):
            process_pending_events()
            time.sleep(0.2)
        return result

    _run_intake("first")

    if args.twice:
        _run_intake("second (idempotency check)")

    # ── Evidence ────────────────────────────────────────────────────────────
    db = SessionLocal()
    try:
        rows = (
            db.query(PrintifyOrder)
            .filter(PrintifyOrder.etsy_receipt_id == str(receipt_id))
            .all()
        )
        n_rows = len(rows)
        row = rows[0] if rows else None
        task = db.query(Task).filter(Task.id == task_id).first()
        task_status = task.status if task else "?"
    finally:
        db.close()

    print("\n" + "=" * 64)
    print("RESULT")
    print("=" * 64)
    print(f"  printify_orders rows for receipt {receipt_id} : {n_rows}")
    if row:
        print(f"  order row id        : {row.id}")
        print(f"  origin              : {row.origin}")
        print(f"  status              : {row.status}")
        print(f"  printify_order_id   : {row.printify_order_id}")
        print(f"  line_items          : {row.line_items_json}")
    print(f"  task {task_id} status : {task_status}")

    idempotent_ok = (n_rows == 1)
    fulfilled_ok = bool(row and row.status == "submitted" and row.printify_order_id)

    print("\n  CHECKS")
    print(f"   [{'PASS' if idempotent_ok else 'FAIL'}] exactly one Printify order row for the receipt "
          f"(idempotency){' — even after --twice' if args.twice else ''}")
    print(f"   [{'PASS' if fulfilled_ok else 'FAIL'}] order reached status=submitted with a printify_order_id")
    print(f"   [{'PASS' if row and row.origin == SEEDED_ORIGIN else 'FAIL'}] order clearly marked origin='seeded_test'")

    if idempotent_ok and fulfilled_ok and row and row.origin == SEEDED_ORIGIN:
        print("\n  ✓ SEEDED post-sale flow validated: sale received → Printify order created (on-hold).")
        sys.exit(0)
    else:
        print("\n  ✗ SEEDED post-sale flow did NOT fully validate — inspect output above.")
        sys.exit(1)


if __name__ == "__main__":
    main()
