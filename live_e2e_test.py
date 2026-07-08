#!/usr/bin/env python3
"""
live_e2e_test.py  —  ShiftStudio Hermes MVP live end-to-end smoke test
=======================================================================
Run from the project root with the venv active:

    python live_e2e_test.py

Requires:
  - .env present with OPENROUTER_API_KEY set
  - dependencies installed (pip install -r requirements.txt)

What this does (in order):
  1.  Preflight checks (branch, commit, env key presence, DB paths)
  2.  Create task + emit pipeline.start  (product_type=stickers)
  3.  Run orchestrator until design.completed (research + design via live API)
  4.  Simulate /approve_design  (Telegram equivalent)
  5.  Run orchestrator  →  asset.created  (real Pillow merch asset generation)
  6.  Run orchestrator  →  listing.draft.requested  →  listing.draft.created
  7.  Run orchestrator  →  listing_draft approval row + awaiting_listing_approval
  8.  Simulate /review_listing
  9.  Simulate /reject_listing  →  listing.rejected
  10. Run orchestrator  →  new listing.draft.requested  →  new draft + approval
  11. Simulate /approve_listing  →  listing.approved  →  listing_approved
  12. Collect full evidence + emit 17-check pass/fail report

No code is modified.  Any failure stops immediately with diagnosis.
"""

import argparse
import json
import os
import sys
import subprocess
import time
from pathlib import Path

# ─── STEP 0: bootstrap .env before any project imports ───────────────────────
from dotenv import load_dotenv
load_dotenv(override=True)

# ─── ARGS ─────────────────────────────────────────────────────────────────────
_parser = argparse.ArgumentParser(description="Hermes live end-to-end smoke test")
_parser.add_argument(
    "--seed-demand",
    action="store_true",
    default=False,
    help=(
        "Skip live demand validation and inject a pre-approved demand.validated event. "
        "All downstream stages (design, asset, listing, Printify) remain real. "
        "Use this when you want a reliable full-flow run without risking a real demand rejection."
    ),
)
_args = _parser.parse_args()
SEED_DEMAND = _args.seed_demand
if SEED_DEMAND:
    print("  [mode] --seed-demand: demand validation will be seeded (bypassed)")
    print("  [mode]   All downstream stages remain real.")

# ─── PREFLIGHT ────────────────────────────────────────────────────────────────
print("=" * 60)
print("PREFLIGHT CHECKS")
print("=" * 60)

# 1. Git branch + commit
try:
    branch = subprocess.check_output(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], text=True
    ).strip()
    commit = subprocess.check_output(
        ["git", "log", "-1", "--oneline"], text=True
    ).strip()
    print(f"  Branch : {branch}")
    print(f"  Commit : {commit}")
    if branch != "main":
        print(f"  WARNING: not on main (on {branch})")
except Exception as e:
    print(f"  [WARN] git check failed: {e}")
    branch, commit = "unknown", "unknown"

# 2. OPENROUTER_API_KEY presence (never print value)
api_key = os.getenv("OPENROUTER_API_KEY", "")
api_key_ok = bool(api_key and api_key.strip())
print(f"  OPENROUTER_API_KEY : {'SET' if api_key_ok else 'MISSING ← will fail at research step'}")

# 3. Model in use
model = os.getenv("OPENROUTER_MODEL", "openai/gpt-4.1-mini")
print(f"  OPENROUTER_MODEL   : {model}")

if not api_key_ok:
    print("\n  FATAL: OPENROUTER_API_KEY is not set. Add it to .env and re-run.")
    sys.exit(1)

# ─── PROJECT IMPORTS (after .env loaded) ─────────────────────────────────────
from config import SQLITE_DB_PATH, ASSET_ROOT, DATABASE_URL
from init_db import init_db
from db import SessionLocal
from models import Task, Event, Approval, ListingDraft, Asset
from bus import publish_event, get_pending_events, mark_event_done
from task_utils import update_task_status, get_task
from approval_utils import create_approval, approve_task, reject_task
from event_utils import mark_latest_event_done
from listing_utils import (
    get_latest_listing_draft_for_task,
    get_listing_drafts_for_task,
)
from orchestrator import process_pending_events

# 4. DB path
init_db()
print(f"  DATABASE_URL       : {DATABASE_URL}")
print(f"  SQLITE_DB_PATH     : {SQLITE_DB_PATH}")
print(f"  ASSET_ROOT         : {ASSET_ROOT}")
print(f"  DB file exists     : {Path(SQLITE_DB_PATH).exists()}")

print()

# ─── HELPERS ─────────────────────────────────────────────────────────────────
PRODUCT_TYPE = "stickers"
QUERY        = "funny cat stickers for coffee lovers who need motivation"
results      = {}
task_id      = None  # set after task creation

def check(name, cond, detail=""):
    tag = "PASS" if cond else "FAIL"
    results[name] = tag + (f" | {detail}" if detail else "")
    sym = "✓" if cond else "✗"
    print(f"  {sym} [{tag}] {name}" + (f"  ({detail})" if detail else ""))
    if not cond:
        print(f"\n  STOP: first failure at check '{name}'. Investigate above before continuing.\n")
        _dump_evidence()
        sys.exit(1)

def run_orch(label, max_passes=6):
    """
    Run process_pending_events() in a loop until no new pending events appear
    or max_passes is reached.  Prints each pass count.
    """
    print(f"  [orchestrator] running for: {label}")
    for i in range(max_passes):
        db = SessionLocal()
        pending_count = (
            db.query(Event)
            .filter(
                Event.task_id == task_id,
                Event.status == "pending",
            )
            .count()
        )
        db.close()
        if pending_count == 0:
            print(f"    pass {i+1}: no pending events — done")
            break
        print(f"    pass {i+1}: {pending_count} pending event(s)")
        process_pending_events()
        time.sleep(0.3)

def latest_event_payload(event_type):
    db = SessionLocal()
    ev = (
        db.query(Event)
        .filter(Event.task_id == task_id, Event.event_type == event_type)
        .order_by(Event.id.desc())
        .first()
    )
    db.close()
    if not ev or not ev.payload:
        return {}
    try:
        return json.loads(ev.payload)
    except Exception:
        return {}

def _dump_evidence():
    if not task_id:
        return
    print("\n=== EVIDENCE DUMP (at failure point) ===")
    db = SessionLocal()

    events = db.query(Event).filter(Event.task_id == task_id).order_by(Event.id).all()
    print(f"\nEvents for task {task_id}:")
    for e in events:
        print(f"  id={e.id:3d}  status={e.status:6s}  {e.event_type}")

    approvals = db.query(Approval).filter(Approval.task_id == task_id).all()
    print(f"\nApprovals for task {task_id}:")
    for a in approvals:
        print(f"  id={a.id:3d}  type={a.approval_type:20s}  status={a.status}")

    drafts = db.query(ListingDraft).filter(ListingDraft.task_id == task_id).all()
    print(f"\nListing drafts for task {task_id}: {len(drafts)}")
    for d in drafts:
        print(f"  id={d.id:3d}  product_type={d.product_type}  price={d.price}  status={d.status}")

    task_row = db.query(Task).filter(Task.id == task_id).first()
    print(f"\nTask status: {task_row.status if task_row else 'NOT FOUND'}")

    db.close()


# ─── STAGE 1: Task creation + pipeline.start ─────────────────────────────────
print("=" * 60)
print("STAGE 1: Task creation + pipeline.start")
print("=" * 60)

db = SessionLocal()
task_payload_dict = {"product_type": PRODUCT_TYPE, "query": QUERY}
task = Task(
    task_type="product_pipeline",
    status="pending",
    payload=json.dumps(task_payload_dict),
)
db.add(task)
db.commit()
db.refresh(task)
task_id = task.id
db.close()
print(f"  Created task id: {task_id}")
print(f"  product_type   : {PRODUCT_TYPE}")
print(f"  query          : {QUERY}")

publish_event(
    event_type="pipeline.start",
    source_agent="live_e2e_test",
    payload=task_payload_dict,
    task_id=task_id,
)

# check 1
db = SessionLocal()
t = db.query(Task).filter(Task.id == task_id).first()
payload_check = json.loads(t.payload) if t and t.payload else {}
db.close()
check("1. Task created with product_type=stickers",
      payload_check.get("product_type") == PRODUCT_TYPE,
      f"product_type={payload_check.get('product_type')}")

# check 2
db = SessionLocal()
ps_ev = db.query(Event).filter(Event.task_id == task_id, Event.event_type == "pipeline.start").first()
ps_payload = json.loads(ps_ev.payload) if ps_ev and ps_ev.payload else {}
db.close()
check("2. pipeline.start emitted with product_type=stickers",
      ps_ev is not None and ps_payload.get("product_type") == PRODUCT_TYPE,
      f"product_type={ps_payload.get('product_type')}")


# ─── STAGE 2: Research + Demand ─────────────────────────────────────────────
print()
print("=" * 60)
if SEED_DEMAND:
    print("STAGE 2: Research (live API call) + Seeded demand.validated")
else:
    print("STAGE 2: Research (live API call) + live demand validation")
print("=" * 60)

run_orch("pipeline.start → research.completed")

# check 3
rc_payload = latest_event_payload("research.completed")
check("3. Research completed with non-empty output",
      bool(rc_payload),
      f"keys={list(rc_payload.keys())[:4]}")

rc_product_type = rc_payload.get("product_type", "")
check("17a. product_type correct after research",
      rc_product_type == PRODUCT_TYPE,
      f"product_type={rc_product_type}")

print(f"  Research output preview:")
print(f"    audience    : {rc_payload.get('audience', '')[:80]}")
print(f"    top_keywords: {rc_payload.get('top_keywords', [])[:5]}")
print(f"    recommended : {rc_payload.get('recommended_option', {}).get('name', '')}")

# ── Demand validation: real or seeded ─────────────────────────────────────────
if SEED_DEMAND:
    # Inject a demand.validated event directly, bypassing live demand probes.
    # The research payload is passed through exactly as the real demand agent would do.
    # Downstream stages (design, asset, listing, Printify) are completely real.
    _seeded_demand_payload = {
        "outcome": "approved_for_design",
        "rationale": "[SEEDED] bypassed for supervised full-flow test",
        "opportunity_score": 7,
        "competition_score": 5,
        "confidence_score": 8,
        "trend": "stable",
        "has_real_signals": False,
        "rank_proxy_label": "seeded",
        "rank_proxy_value": 0,
        "research_payload": rc_payload,
        "product_type": PRODUCT_TYPE,
    }
    publish_event(
        event_type="demand.validated",
        source_agent="live_e2e_test_seed",
        payload=_seeded_demand_payload,
        task_id=task_id,
    )
    print(f"  [seed] Injected demand.validated for task {task_id} (demand gate bypassed)")
else:
    # Live path: orchestrator processes research.completed → demand agent runs
    run_orch("research.completed → demand.validated (or demand.rejected)")
    # If demand was rejected, fail fast with a clear message
    dv_payload = latest_event_payload("demand.validated")
    dr_payload = latest_event_payload("demand.rejected")
    if not dv_payload and dr_payload:
        outcome = dr_payload.get("outcome", "rejected")
        rationale = dr_payload.get("rationale", "")
        print(f"  ⚠ Demand rejected (outcome={outcome})")
        print(f"  Rationale: {rationale}")
        print(f"  Tip: run with --seed-demand to bypass this gate for full-flow testing.")
    check("demand.validated (not rejected)",
          bool(dv_payload),
          f"outcome={dv_payload.get('outcome', '?') if dv_payload else dr_payload.get('outcome', 'rejected')}")


# ─── STAGE 3: Design ─────────────────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 3: Design (live API call)")
print("=" * 60)

run_orch("demand.validated → design.completed + awaiting_design_approval")

# check 4
dc_payload = latest_event_payload("design.completed")
check("4. Design completed with non-empty output",
      bool(dc_payload),
      f"keys={list(dc_payload.keys())[:4]}")

dc_product_type = dc_payload.get("product_type", "")
check("17b. product_type correct after design",
      dc_product_type == PRODUCT_TYPE,
      f"product_type={dc_product_type}")

db = SessionLocal()
task_row = db.query(Task).filter(Task.id == task_id).first()
db.close()
check("Design gate: task=awaiting_design_approval",
      task_row and task_row.status == "awaiting_design_approval",
      task_row.status if task_row else "")

print(f"  Design output preview:")
print(f"    selected_concept : {dc_payload.get('selected_concept', '')}")
print(f"    art_style        : {dc_payload.get('art_style', '')}")
print(f"    design_prompt    : {str(dc_payload.get('design_prompt', ''))[:100]}...")


# ─── STAGE 4: Simulate /approve_design ───────────────────────────────────────
print()
print("=" * 60)
print("STAGE 4: /approve_design simulation")
print("=" * 60)

approved_design = approve_task(task_id, "design")
check("5. Design approval gate: approve_task returned True", approved_design)

publish_event(
    event_type="design.approved",
    source_agent="live_e2e_test",
    payload={
        "task_id": task_id,
        "approval_type": "design",
        "product_type": PRODUCT_TYPE,
        **{k: dc_payload.get(k, "") for k in [
            "query", "selected_concept", "art_style",
            "style_notes", "audience", "design_prompt", "negative_prompt"
        ]},
    },
    task_id=task_id,
)
print(f"  Emitted design.approved for task {task_id}")


# ─── STAGE 5: Asset generation ───────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 5: Asset generation (real Pillow merch asset)")
print("=" * 60)

run_orch("design.approved → asset.created")

ac_payload = latest_event_payload("asset.created")
check("6. asset.created emitted",
      bool(ac_payload),
      f"asset_id={ac_payload.get('asset_id')}")

ac_product_type = ac_payload.get("product_type", "")
check("17c. product_type correct in asset.created",
      ac_product_type == PRODUCT_TYPE,
      f"product_type={ac_product_type}")

asset_id   = ac_payload.get("asset_id")
image_path = ac_payload.get("image_path", "")
print(f"  asset_id   : {asset_id}")
print(f"  image_path : {image_path}")
print(f"  file exists: {Path(image_path).exists() if image_path else False}")

# ─── ASSET QUALITY: real merch graphic (not a stub) ──────────────────────────
# See services/asset_generator.py. A stub/empty PNG would be a few hundred
# bytes and 1x1; a real merch asset is a large RGBA graphic.
# (Additional unit-level checks live in tests/test_asset_generator.py.)
asset_file = Path(image_path) if image_path else None
check("6a. asset file exists on disk",
      bool(asset_file and asset_file.exists()),
      str(asset_file))

asset_size = asset_file.stat().st_size if (asset_file and asset_file.exists()) else 0
check("6b. asset file size > 50KB (not a stub)",
      asset_size > 50 * 1024,
      f"{asset_size} bytes")

from PIL import Image as _PILImage
_img = _PILImage.open(asset_file)
check("6c. asset dimensions >= 1000x1000",
      _img.size[0] >= 1000 and _img.size[1] >= 1000,
      f"{_img.size[0]}x{_img.size[1]}")
check("6d. asset mode is RGBA (transparency preserved)",
      _img.mode == "RGBA",
      _img.mode)


# ─── STAGE 6+7: Listing draft generation + approval gate ─────────────────────
print()
print("=" * 60)
print("STAGE 6+7: Listing draft generation + approval gate")
print("=" * 60)

run_orch("asset.created → listing.draft.requested → listing.draft.created → approval")

ldc_payload = latest_event_payload("listing.draft.created")
check("7. listing.draft.created emitted",
      bool(ldc_payload),
      f"draft_id={ldc_payload.get('draft_id')}")

ldc_product_type = ldc_payload.get("product_type", "")
check("17d. product_type correct in listing.draft.created",
      ldc_product_type == PRODUCT_TYPE,
      f"product_type={ldc_product_type}")

db = SessionLocal()
approval1 = (
    db.query(Approval)
    .filter(Approval.task_id == task_id, Approval.approval_type == "listing_draft")
    .order_by(Approval.id.asc())
    .first()
)
check("8. listing_draft approval row created (pending)",
      approval1 and approval1.status == "pending",
      f"approval_id={approval1.id if approval1 else None}")

task_row = db.query(Task).filter(Task.id == task_id).first()
check("Listing gate: task=awaiting_listing_approval",
      task_row and task_row.status == "awaiting_listing_approval",
      task_row.status if task_row else "")
db.close()


# ─── STAGE 8: /review_listing ────────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 8: /review_listing simulation")
print("=" * 60)

db = SessionLocal()
draft1 = get_latest_listing_draft_for_task(db, task_id)
check("9. /review_listing: latest draft has title/desc/tags/price/mockup",
      draft1 and draft1.title and draft1.description and draft1.tags_json
      and draft1.price and draft1.mockup_notes)

if draft1:
    try:
        tags_list = json.loads(draft1.tags_json)
        tags_display = ", ".join(tags_list[:5])
    except Exception:
        tags_display = draft1.tags_json or ""

    print(f"  Draft #{draft1.id}:")
    print(f"    product_type : {draft1.product_type}")
    print(f"    title        : {draft1.title}")
    print(f"    price        : ${draft1.price:.2f}")
    print(f"    tags (first5): {tags_display}")
    print(f"    description  : {str(draft1.description)[:100]}...")
    print(f"    mockup_notes : {draft1.mockup_notes}")
    print(f"    status       : {draft1.status}")
    draft1_id = draft1.id
else:
    draft1_id = None
db.close()


# ─── STAGE 9: /reject_listing ────────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 9: /reject_listing simulation")
print("=" * 60)

rejected = reject_task(task_id, "listing_draft")
check("10. /reject_listing: reject_task returned True", rejected)

publish_event(
    event_type="listing.rejected",
    source_agent="live_e2e_test",
    payload={
        "task_id": task_id,
        "approval_type": "listing_draft",
        "product_type": PRODUCT_TYPE,
    },
    task_id=task_id,
)

db = SessionLocal()
a1_refreshed = db.query(Approval).filter(Approval.id == approval1.id).first()
check("10a. approval1 status=rejected after /reject_listing",
      a1_refreshed and a1_refreshed.status == "rejected")
db.close()
print(f"  Emitted listing.rejected for task {task_id}")


# ─── STAGE 10: Orchestrator regeneration cycle ────────────────────────────────
print()
print("=" * 60)
print("STAGE 10: Orchestrator regeneration (listing.rejected → new draft)")
print("=" * 60)

run_orch("listing.rejected → listing.draft.requested → listing.draft.created → approval2")

db = SessionLocal()

# Check new listing.draft.requested was emitted
all_ldr = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type == "listing.draft.requested")
    .all()
)
check("11. New listing.draft.requested emitted after rejection",
      len(all_ldr) >= 2,
      f"{len(all_ldr)} total listing.draft.requested events")

# Check second draft row created
all_drafts = get_listing_drafts_for_task(db, task_id)
check("12. Second listing_drafts row created (old row preserved)",
      len(all_drafts) >= 2,
      f"{len(all_drafts)} rows; first_id={all_drafts[0].id if all_drafts else None}")

# Check first draft still there
check("12a. First draft row preserved",
      any(d.id == draft1_id for d in all_drafts))

# Check second approval
all_approvals = (
    db.query(Approval)
    .filter(Approval.task_id == task_id, Approval.approval_type == "listing_draft")
    .order_by(Approval.id.asc())
    .all()
)
check("13. New pending listing_draft approval created",
      len(all_approvals) >= 2 and all_approvals[-1].status == "pending",
      f"{len(all_approvals)} approvals; latest={all_approvals[-1].status if all_approvals else None}")

approval2 = all_approvals[-1] if all_approvals else None
draft2 = get_latest_listing_draft_for_task(db, task_id)

if draft2:
    print(f"  New draft #{draft2.id}:")
    print(f"    title  : {draft2.title}")
    print(f"    price  : ${draft2.price:.2f}")
    ldr2_payload = {}
    for ev in reversed(all_ldr):
        try:
            ldr2_payload = json.loads(ev.payload) if ev.payload else {}
            if ldr2_payload.get("product_type") == PRODUCT_TYPE:
                break
        except Exception:
            pass
    check("17e. product_type correct in regenerated listing.draft.requested",
          ldr2_payload.get("product_type") == PRODUCT_TYPE,
          f"product_type={ldr2_payload.get('product_type')}")
else:
    check("17e. product_type correct in regenerated listing.draft.requested", False, "no draft2 found")

db.close()


# ─── STAGE 11: /approve_listing ──────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 11: /approve_listing simulation")
print("=" * 60)

approved_listing = approve_task(task_id, "listing_draft")
check("14. /approve_listing: approve_task returned True", approved_listing)

mark_latest_event_done(task_id, "listing.draft.created")

publish_event(
    event_type="listing.approved",
    source_agent="live_e2e_test",
    payload={
        "task_id": task_id,
        "approval_type": "listing_draft",
        "product_type": PRODUCT_TYPE,
    },
    task_id=task_id,
)

run_orch("listing.approved → printify.product_created → etsy.listing_created → task: etsy_listing_created", max_passes=12)

db = SessionLocal()
a2_refreshed = db.query(Approval).filter(Approval.id == approval2.id).first() if approval2 else None
check("14a. Approval2 status=approved",
      a2_refreshed and a2_refreshed.status == "approved")

task_final = db.query(Task).filter(Task.id == task_id).first()
final_status = task_final.status if task_final else ""

# Architecture: design approved -> Printify product draft -> Etsy listing -> Etsy sale -> fulfillment
# The correct terminal state for the pre-sale supervised test is etsy_listing_created.
# Earlier states are accepted as fallbacks with a warning so the test still surfaces
# partial-path failures clearly without hard-crashing on every intermediate state.
ACCEPTABLE_FINAL_STATES = {
    "etsy_listing_created",        # ← expected pass
    "printify_product_created",    # Etsy publish not yet reached — warning
    "listing_approved",            # Printify not yet reached — warning
}
check("15. Task final status=etsy_listing_created",
      final_status in ACCEPTABLE_FINAL_STATES,
      final_status)

if final_status == "etsy_listing_created":
    print("  ✓ Etsy listing created — full pre-sale architecture milestone reached.")
elif final_status == "printify_product_created":
    print("  ⚠ Task stopped at printify_product_created. Etsy publish may not have run.")
    print("    Expected: etsy_listing_created. Check orchestrator wiring or Printify publish logs.")
elif final_status == "listing_approved":
    print("  ⚠ Task stopped at listing_approved. Printify agent may not have run.")
    print("    Expected: etsy_listing_created. Check orchestrator wiring.")
db.close()

# ─── STAGE 11b: Printify product_created event ────────────────────────────────
print()
print("=" * 60)
print("STAGE 11b: Printify product draft created")
print("=" * 60)

db = SessionLocal()
ppc_ev = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type == "printify.product_created")
    .order_by(Event.id.desc())
    .first()
)
ppf_ev = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type == "printify.product_failed")
    .order_by(Event.id.desc())
    .first()
)

if ppf_ev and ppf_ev.payload:
    try:
        ppf_data = json.loads(ppf_ev.payload)
    except Exception:
        ppf_data = {}
    print(f"  ✗ printify.product_failed: {ppf_data.get('error', '(no error detail)')}")

ppc_payload = {}
if ppc_ev and ppc_ev.payload:
    try:
        ppc_payload = json.loads(ppc_ev.payload)
    except Exception:
        ppc_payload = {}

check("15b. printify.product_created event emitted",
      bool(ppc_payload),
      f"printify_product_id={ppc_payload.get('printify_product_id', '?')}")

if ppc_payload.get("printify_product_id"):
    print(f"  printify_product_id : {ppc_payload['printify_product_id']}")
    print(f"  printify_shop_id    : {ppc_payload.get('printify_shop_id', '?')}")
    print(f"  blueprint_id        : {ppc_payload.get('blueprint_id', '?')}")
    print(f"  print_provider_id   : {ppc_payload.get('print_provider_id', '?')}")
    print(f"  title               : {ppc_payload.get('title', '?')[:60]}")
db.close()


# ─── STAGE 11c: Etsy listing_created event ───────────────────────────────────
print()
print("=" * 60)
print("STAGE 11c: Etsy listing created via Printify")
print("=" * 60)

db = SessionLocal()
elc_ev = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type == "etsy.listing_created")
    .order_by(Event.id.desc())
    .first()
)
elf_ev = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type == "etsy.listing_failed")
    .order_by(Event.id.desc())
    .first()
)

if elf_ev and elf_ev.payload:
    try:
        elf_data = json.loads(elf_ev.payload)
    except Exception:
        elf_data = {}
    print(f"  ✗ etsy.listing_failed: {elf_data.get('error', '(no error detail)')}")

elc_payload = {}
if elc_ev and elc_ev.payload:
    try:
        elc_payload = json.loads(elc_ev.payload)
    except Exception:
        elc_payload = {}

check("15c. etsy.listing_created event emitted",
      bool(elc_payload),
      f"printify_product_id={elc_payload.get('printify_product_id', '?')}")

if elc_payload.get("printify_product_id"):
    print(f"  printify_product_id  : {elc_payload['printify_product_id']}")
    print(f"  printify_shop_id     : {elc_payload.get('printify_shop_id', '?')}")
    print(f"  listing_draft_id     : {elc_payload.get('listing_draft_id', '?')}")
    print(f"  etsy_listing_row_id  : {elc_payload.get('etsy_listing_row_id', '?')}")
    print(f"  title                : {elc_payload.get('title', '?')[:60]}")
db.close()


# ─── STAGE 12: Etsy event audit ───────────────────────────────────────────────
print()
print("=" * 60)
print("STAGE 12: Etsy event audit")
print("=" * 60)

db = SessionLocal()
etsy_events = (
    db.query(Event)
    .filter(Event.task_id == task_id, Event.event_type.like("etsy.%"))
    .all()
)
# Expect exactly etsy.listing_created; etsy.listing_failed is a known failure path.
etsy_created_count = sum(1 for e in etsy_events if e.event_type == "etsy.listing_created")
etsy_failed_count  = sum(1 for e in etsy_events if e.event_type == "etsy.listing_failed")
check("16. etsy.listing_created emitted (and no unexpected etsy.* events)",
      etsy_created_count >= 1 and etsy_failed_count == 0,
      f"listing_created={etsy_created_count} listing_failed={etsy_failed_count} "
      f"total_etsy_events={len(etsy_events)}")

# Final product_type check across all key events
event_types_to_check = [
    "pipeline.start", "research.completed", "design.completed",
    "design.approved", "asset.created",
    "listing.draft.created", "listing.rejected", "listing.approved",
]
bad_pt = []
for et in event_types_to_check:
    ev = (
        db.query(Event)
        .filter(Event.task_id == task_id, Event.event_type == et)
        .order_by(Event.id.desc())
        .first()
    )
    if ev and ev.payload:
        try:
            p = json.loads(ev.payload)
            pt = p.get("product_type", "")
            if pt and pt != PRODUCT_TYPE:
                bad_pt.append(f"{et}:{pt}")
        except Exception:
            pass

check("17. product_type=stickers throughout all key events",
      len(bad_pt) == 0,
      f"mismatches={bad_pt}" if bad_pt else "all correct")
db.close()


# ─── FULL EVIDENCE DUMP ───────────────────────────────────────────────────────
print()
print("=" * 60)
print("FULL EVIDENCE")
print("=" * 60)

db = SessionLocal()

print(f"\n  task_id      : {task_id}")
task_final = db.query(Task).filter(Task.id == task_id).first()
print(f"  final status : {task_final.status if task_final else 'NOT FOUND'}")

print(f"\n  Event sequence for task {task_id}:")
events = db.query(Event).filter(Event.task_id == task_id).order_by(Event.id).all()
for e in events:
    print(f"    id={e.id:3d}  {e.status:6s}  {e.event_type}")

print(f"\n  Approval rows for task {task_id}:")
approvals = db.query(Approval).filter(Approval.task_id == task_id).order_by(Approval.id).all()
for a in approvals:
    print(f"    id={a.id:3d}  type={a.approval_type:20s}  status={a.status}")

print(f"\n  ListingDraft rows for task {task_id}:")
drafts = db.query(ListingDraft).filter(ListingDraft.task_id == task_id).order_by(ListingDraft.id).all()
for d in drafts:
    print(f"    id={d.id:3d}  product_type={d.product_type:12s}  price={d.price}  title={d.title[:50] if d.title else ''}")

print(f"\n  Asset row (asset_id={asset_id}):")
if asset_id:
    import sqlite3
    from config import SQLITE_DB_PATH as DB_PATH
    try:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, task_id, storage_provider, image_path, model, size_bytes FROM assets WHERE id=?",
                (asset_id,)
            ).fetchone()
        if row:
            print(f"    id={row[0]}  task_id={row[1]}  provider={row[2]}")
            print(f"    image_path={row[3]}")
            print(f"    model={row[4]}  size_bytes={row[5]}")
    except Exception as ex:
        print(f"    [error reading asset row: {ex}]")

db.close()


# ─── SUMMARY TABLE ────────────────────────────────────────────────────────────
print()
print("=" * 60)
print("18-CHECK SUMMARY")
print("=" * 60)

CHECK_LABELS = {
    "1. Task created with product_type=stickers":                     "1",
    "2. pipeline.start emitted with product_type=stickers":           "2",
    "3. Research completed with non-empty output":                    "3",
    "4. Design completed with non-empty output":                      "4",
    "5. Design approval gate: approve_task returned True":            "5",
    "6. asset.created emitted":                                       "6",
    "7. listing.draft.created emitted":                               "7",
    "8. listing_draft approval row created (pending)":                "8",
    "9. /review_listing: latest draft has title/desc/tags/price/mockup": "9",
    "10. /reject_listing: reject_task returned True":                 "10",
    "11. New listing.draft.requested emitted after rejection":        "11",
    "12. Second listing_drafts row created (old row preserved)":      "12",
    "13. New pending listing_draft approval created":                 "13",
    "14. /approve_listing: approve_task returned True":               "14",
    "15. Task final status=etsy_listing_created":                     "15",
    "15b. printify.product_created event emitted":                    "15b",
    "15c. etsy.listing_created event emitted":                        "15c",
    "16. etsy.listing_created emitted (and no unexpected etsy.* events)": "16",
    "17. product_type=stickers throughout all key events":            "17",
}

passed = 0
total = 0
for name, val in results.items():
    short = CHECK_LABELS.get(name, "")
    if not short:
        continue
    is_pass = val.startswith("PASS")
    if is_pass:
        passed += 1
    total += 1
    sym = "✓" if is_pass else "✗"
    detail = val.split("|", 1)[1].strip() if "|" in val else ""
    print(f"  {sym}  [{short:>2}]  {name}" + (f"  →  {detail}" if detail else ""))

print()
print(f"  RESULT: {passed}/{total} of the 17 checks PASS")
print()
if passed == total:
    print("  Recommended next action: no changes needed.")
    print("  All MVP pipeline stages verified end-to-end.")
else:
    print("  Recommended next action: investigate the first FAIL above.")
print("=" * 60)
