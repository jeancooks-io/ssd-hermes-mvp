#!/usr/bin/env python3
"""
etsy_receipt_poller.py — LIVE trigger for the Etsy-sale -> Printify fulfillment
flow shipped in PR #9.

What it is
----------
The lightest operationally-credible real trigger for a solo VPS deployment: a
polling loop (NOT a webhook). Hermes has no public HTTP surface today — the only
long-lived processes are the orchestrator (`while True: sleep(2)`) and the
Telegram bot (`run_polling()`), both poll-based. A webhook would mean standing
up a public HTTPS endpoint + TLS + Etsy webhook registration + signature
verification from scratch. Polling needs none of that, and matches the existing
process model, so it is the right choice here.

What it does each cycle
-----------------------
1. Backfill any NULL `etsy_listings.etsy_listing_id` via Printify's stored
   external listing reference (etsy_mapping) so real receipts can map home.
2. Fetch paid, unshipped receipts from Etsy (etsy_client.get_paid_receipts),
   filtered by a watermark timestamp so we don't refetch the whole history.
3. Feed each receipt through the SAME intake used by the seed script and a real
   webhook would use: agents.etsy_order_agent.intake_etsy_sale(origin="live").
   Only the caller is new — mapping, idempotency, on-hold order creation and the
   event contract are exactly PR #9's.
4. Drive the orchestrator so etsy.sale_received -> printify.order_created.
5. Advance the watermark to the newest receipt timestamp seen.

Idempotency
-----------
The DB `UNIQUE(etsy_receipt_id)` constraint is the real guarantee — a receipt
seen twice never creates a second Printify order. The watermark is only a
work-saving optimization (avoid re-fetching already-handled receipts); it is
intentionally inclusive at the boundary and relies on DB idempotency for
correctness, so no receipt is ever skipped.

Safety
------
Fulfillment stays on-hold (create_order is unchanged). With no PRINTIFY_API_KEY,
order creation falls back to dry-run exactly as PR #9 defined. With no Etsy
credentials, the poller cleanly no-ops (nothing to poll) — the seeded path is
unaffected.

Deployment (match the orchestrator; do not introduce a new paradigm)
--------------------------------------------------------------------
Run it the same way orchestrator.py is kept alive on the VPS. Examples:
    # foreground / tmux
    python etsy_receipt_poller.py
    # one cycle (cron every minute)
    * * * * * cd /root/shiftstudio-agents && python etsy_receipt_poller.py --once
    # systemd: a unit mirroring the orchestrator service, ExecStart=python etsy_receipt_poller.py
"""

import argparse
import logging
import time

from dotenv import load_dotenv

load_dotenv(override=True)

from agents.etsy_order_agent import LIVE_ORIGIN, intake_etsy_sale
from config import ETSY_POLL_INTERVAL_SECONDS, ETSY_SHOP_ID, PRINTIFY_API_KEY
from db import SessionLocal
from etsy_client import EtsyAPIError, EtsyConfigError, credentials_present, get_paid_receipts
from etsy_mapping import backfill_etsy_listing_ids
from init_db import init_db
from models import Setting
from orchestrator import process_pending_events

logger = logging.getLogger(__name__)

WATERMARK_KEY = "etsy_receipt_poller.max_created_ts"


# ── Watermark (stored in the existing Settings table — no new table) ─────────

def get_watermark(db):
    """Return the last processed receipt `created_timestamp` (int) or None."""
    row = db.query(Setting).filter(Setting.key == WATERMARK_KEY).first()
    if not row or not row.value:
        return None
    try:
        return int(row.value)
    except (ValueError, TypeError):
        return None


def set_watermark(db, ts):
    """Persist the newest receipt `created_timestamp` seen (idempotent upsert)."""
    if ts is None:
        return
    row = db.query(Setting).filter(Setting.key == WATERMARK_KEY).first()
    if row:
        row.value = str(int(ts))
    else:
        db.add(Setting(key=WATERMARK_KEY, value=str(int(ts))))
    db.commit()


def _drain_orchestrator(max_cycles=8):
    """Run the orchestrator until the sale/fulfillment events are processed."""
    from bus import get_pending_events

    for _ in range(max_cycles):
        if not get_pending_events():
            break
        process_pending_events()


def poll_once(shop_id=None, run_backfill=True):
    """
    Run a single poll cycle. Returns a summary dict (handy for --once and tests).

    Safe no-op (status='no_credentials') when Etsy credentials are absent.
    """
    shop_id = shop_id or ETSY_SHOP_ID

    if not credentials_present():
        print(
            "[Etsy Poller] Etsy credentials not configured — nothing to poll. "
            "Set ETSY_API_KEY, ETSY_ACCESS_TOKEN and ETSY_SHOP_ID to go live. "
            "(Seeded/dry-run path is unaffected.)"
        )
        return {"status": "no_credentials", "processed": 0}
    if not shop_id:
        print("[Etsy Poller] ETSY_SHOP_ID not set — cannot poll receipts.")
        return {"status": "no_shop_id", "processed": 0}

    init_db()

    # 1. Make sure listings can map home before we intake any receipt.
    if run_backfill:
        try:
            backfill_etsy_listing_ids()
        except Exception as exc:  # noqa: BLE001 — backfill is best-effort
            logger.warning("[etsy_poller] listing-id backfill skipped: %s", exc)

    # 2. Fetch new paid receipts since the watermark.
    db = SessionLocal()
    try:
        min_created = get_watermark(db)
    finally:
        db.close()

    dry_run = not PRINTIFY_API_KEY
    try:
        receipts = get_paid_receipts(shop_id, min_created=min_created)
    except EtsyConfigError as exc:
        print(f"[Etsy Poller] {exc}")
        return {"status": "no_credentials", "processed": 0}
    except EtsyAPIError as exc:
        logger.error("[etsy_poller] Etsy API error: %s", exc)
        print(f"[Etsy Poller] Etsy API error — will retry next cycle: {exc}")
        return {"status": "api_error", "processed": 0, "error": str(exc)}

    print(
        f"[Etsy Poller] fetched {len(receipts)} paid receipt(s) "
        f"since watermark={min_created} (dry_run={dry_run})"
    )

    # 3-4. Intake each receipt through PR #9's path, then drive fulfillment.
    processed = 0
    max_ts = min_created
    outcomes = []
    for receipt in receipts:
        receipt_id = receipt.get("receipt_id")
        try:
            result = intake_etsy_sale(receipt, origin=LIVE_ORIGIN, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 — one bad receipt must not stop the loop
            logger.error("[etsy_poller] intake failed for receipt %s: %s", receipt_id, exc)
            outcomes.append({"receipt_id": receipt_id, "status": "intake_error", "error": str(exc)})
            continue
        _drain_orchestrator()
        processed += 1
        outcomes.append({"receipt_id": receipt_id, "status": result.get("status")})

        ts = receipt.get("created_timestamp")
        if isinstance(ts, (int, float)) and (max_ts is None or ts > max_ts):
            max_ts = int(ts)

    # 5. Advance the watermark.
    if max_ts is not None and max_ts != min_created:
        db = SessionLocal()
        try:
            set_watermark(db, max_ts)
        finally:
            db.close()

    print(f"[Etsy Poller] cycle complete — {processed} receipt(s) processed.")
    return {"status": "ok", "processed": processed, "watermark": max_ts, "outcomes": outcomes}


def poll_all_stores(run_backfill=True):
    """Poll every registered active Etsy store; fall back to ETSY_SHOP_ID.

    With no Etsy stores registered this behaves exactly like poll_once().
    """
    init_db()
    from stores import etsy_shop_ids_to_poll

    shop_ids = etsy_shop_ids_to_poll()
    if not shop_ids:
        return [poll_once(run_backfill=run_backfill)]
    results = []
    for i, sid in enumerate(shop_ids):
        # The listing-id backfill covers all stores, so run it once per cycle.
        results.append(poll_once(shop_id=sid, run_backfill=run_backfill and i == 0))
    return results


def run_poller(interval=None, run_backfill=True):
    """Long-lived loop mirroring orchestrator.run_orchestrator()."""
    interval = interval or ETSY_POLL_INTERVAL_SECONDS
    print(f"Etsy receipt poller started (interval={interval}s)...")
    while True:
        try:
            poll_all_stores(run_backfill=run_backfill)
        except Exception as exc:  # noqa: BLE001 — never let one cycle kill the loop
            logger.error("[etsy_poller] unexpected error in poll cycle: %s", exc, exc_info=True)
        time.sleep(interval)


def main():
    ap = argparse.ArgumentParser(description="Poll Etsy for paid receipts and drive Printify fulfillment.")
    ap.add_argument("--once", action="store_true", help="Run a single poll cycle then exit (cron-friendly).")
    ap.add_argument("--interval", type=int, default=None, help="Seconds between polls (loop mode).")
    ap.add_argument("--no-backfill", action="store_true", help="Skip the listing-id backfill sweep this run.")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO)

    if args.once:
        poll_all_stores(run_backfill=not args.no_backfill)
    else:
        run_poller(interval=args.interval, run_backfill=not args.no_backfill)


if __name__ == "__main__":
    main()
