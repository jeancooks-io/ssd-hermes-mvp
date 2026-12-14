import json
import os
import time
from bus import get_pending_events, mark_event_done, publish_event
from agents.research_agent import handle_research
from agents.demand_agent import handle_demand_validation
from agents.design_agent import handle_design
from agents.niche_discovery_agent import handle_niche_discovery
from task_utils import update_task_status
from approval_utils import create_approval
from agents.asset_agent import generate_design_asset
from agents.etsy_agent import handle_listing_draft, handle_etsy_publish
from agents.printify_agent import handle_printify, handle_printify_order
from asset_repository import insert_asset_record
from db import SessionLocal
from models import Event as EventModel
import telegram_notifier


def _latest_event_payload(task_id, event_type):
    """Return the parsed payload of the most recent event of a type for a task.

    Used to recover the full design brief / research brief at asset time, since
    the design.approved approval payload only reliably carries product_type.
    Returns {} if no such event exists.
    """
    db = SessionLocal()
    try:
        evt = (
            db.query(EventModel)
            .filter(
                EventModel.task_id == task_id,
                EventModel.event_type == event_type,
            )
            .order_by(EventModel.id.desc())
            .first()
        )
        if not evt or not evt.payload:
            return {}
        return json.loads(evt.payload) if isinstance(evt.payload, str) else evt.payload
    finally:
        db.close()


# How many times a design may be rejected and redone before the run stops.
DESIGN_MAX_ATTEMPTS = int(os.getenv("DESIGN_MAX_ATTEMPTS", "3"))


class _SyntheticEvent:
    """Minimal event-like wrapper so agents receive data in the shape they expect."""

    def __init__(self, task_id, payload):
        self.task_id = task_id
        self.payload = json.dumps(payload) if isinstance(payload, dict) else payload


def _count_events(task_id, event_type):
    db = SessionLocal()
    try:
        return (
            db.query(EventModel)
            .filter(EventModel.task_id == task_id, EventModel.event_type == event_type)
            .count()
        )
    finally:
        db.close()


def _research_brief_for_task(task_id):
    """The research brief the design agent originally worked from."""
    brief = _latest_event_payload(task_id, "demand.validated").get("research_payload")
    return brief or _latest_event_payload(task_id, "research.completed")


def process_pending_events():
        events = get_pending_events()

        for event in events:
            if event.event_type == "pipeline.start":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                query = (payload.get("query") or "").strip()
                if query:
                    # Manual path: query provided — skip niche discovery, go straight to research
                    print(f"[Orchestrator] pipeline.start: query provided — routing to research directly")
                    update_task_status(event.task_id, "running_research")
                    handle_research(event)
                else:
                    # Automatic path: product_type-only — run niche discovery first
                    print(f"[Orchestrator] pipeline.start: no query — routing to niche discovery")
                    update_task_status(event.task_id, "running_niche_discovery")
                    handle_niche_discovery(event)
                mark_event_done(event.id)

            elif event.event_type == "niche.selected":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                print(
                    f"[Orchestrator] Niche selected for task {event.task_id}: "
                    f"'{payload.get('selected_niche')}' via query='{payload.get('selected_query')}'"
                )

                telegram_notifier.notify_niche_selected(payload)

                synthetic_payload = {
                    "product_type": payload["product_type"],
                    "query":        payload["selected_query"],
                    "audience":     payload.get("selected_buyer_intent", ""),
                    "niche":        payload.get("selected_niche", ""),
                }

                class _NicheSelectedSyntheticEvent:
                    def __init__(self, task_id, pl):
                        self.task_id = task_id
                        self.payload = json.dumps(pl) if isinstance(pl, dict) else pl

                synthetic_event = _NicheSelectedSyntheticEvent(event.task_id, synthetic_payload)
                update_task_status(event.task_id, "running_research")
                handle_research(synthetic_event)
                mark_event_done(event.id)

            elif event.event_type == "niche.rejected":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                reason  = payload.get("reason", "unknown")
                print(f"[Orchestrator] Niche rejected for task {event.task_id}: reason={reason}")
                telegram_notifier.notify_niche_rejected(payload)
                update_task_status(event.task_id, "no_viable_niche_found")
                mark_event_done(event.id)

            elif event.event_type == "research.completed":
                # ── Demand-validation gate ────────────────────────────────────────
                # research.completed now routes through demand validation instead of
                # directly to design. The demand agent emits demand.validated or
                # demand.rejected based on signal quality.
                print(f"[Orchestrator] Research completed for task {event.task_id} — running demand validation")
                update_task_status(event.task_id, "running_demand_validation")
                handle_demand_validation(event)
                mark_event_done(event.id)

            elif event.event_type == "demand.validated":
                # Demand approved — proceed to design using the research payload
                # carried inside the demand.validated payload.
                print(f"[Orchestrator] Demand validated for task {event.task_id} — running design")
                update_task_status(event.task_id, "running_design")

                demand_payload = (
                    json.loads(event.payload)
                    if isinstance(event.payload, str)
                    else event.payload
                )

                # The demand.validated payload carries research_payload so design
                # agent has full research context without an extra DB query.
                # Reconstruct a minimal event-like object the design agent expects.
                research_payload = demand_payload.get("research_payload", {})
                if not research_payload:
                    # Fallback: recover from the stored research.completed event
                    research_payload = _latest_event_payload(event.task_id, "research.completed")

                # Wrap the research payload so handle_design() receives data
                # in the format it expects.
                synthetic_event = _SyntheticEvent(event.task_id, research_payload)
                handle_design(synthetic_event)
                mark_event_done(event.id)

            elif event.event_type == "demand.rejected":
                # Demand rejected — log and stop this task. No design will run.
                demand_payload = (
                    json.loads(event.payload)
                    if isinstance(event.payload, str)
                    else event.payload
                )
                outcome = demand_payload.get("outcome", "rejected")
                rationale = demand_payload.get("rationale", "")
                print(
                    f"[Orchestrator] Demand rejected for task {event.task_id} | "
                    f"outcome={outcome} | {rationale}"
                )
                update_task_status(event.task_id, "demand_rejected")
                mark_event_done(event.id)

            elif event.event_type == "design.completed":
                if event.task_id is None:
                    print(
                        f"[Orchestrator] WARNING: design.completed event id={event.id} "
                        "has task_id=None — skipping (stale/orphan event)."
                    )
                    mark_event_done(event.id)
                    continue
                print(f"[Orchestrator] Design completed for task {event.task_id}")
                design_payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                design_payload.setdefault("task_id", event.task_id)
                telegram_notifier.notify_design_completed(design_payload)
                create_approval(event.task_id, "design")
                update_task_status(event.task_id, "awaiting_design_approval")
                mark_event_done(event.id)

            elif event.event_type == "design.approved":
                print(f"[Orchestrator] Design approved for task {event.task_id}")
                update_task_status(event.task_id, "running_asset_generation")

                try:
                    payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload

                    product_type = payload.get("product_type")
                    if not product_type:
                        raise ValueError(
                            f"design.approved event for task {event.task_id} "
                            "is missing product_type — approval payload was not propagated correctly."
                        )

                    # The approval payload only reliably carries product_type
                    # (see telegram_bot.approve_design). Recover the full design
                    # brief (incl. color_palette + text_idea) and the research
                    # brief from their source events so the asset generator has
                    # the fields it needs, preferring the approval payload when set.
                    design_brief = _latest_event_payload(event.task_id, "design.completed")
                    research_payload = _latest_event_payload(event.task_id, "research.completed")

                    def _field(name, default=""):
                        val = payload.get(name)
                        if val:
                            return val
                        return design_brief.get(name, default)

                    approved_design_payload = {
                        "product_type": product_type,
                        "query": _field("query"),
                        "selected_concept": _field("selected_concept"),
                        "art_style": _field("art_style"),
                        "style_notes": _field("style_notes"),
                        "audience": _field("audience"),
                        "design_prompt": _field("design_prompt"),
                        "negative_prompt": _field("negative_prompt"),
                        "color_palette": _field("color_palette", []),
                        "text_idea": _field("text_idea"),
                    }

                    result = generate_design_asset(
                        task_id=event.task_id,
                        approved_design_payload=approved_design_payload,
                        research_payload=research_payload,
                    )

                    asset_id = insert_asset_record(result)

                    print(
                        f"[Orchestrator] Asset created for task {event.task_id} "
                        f"(asset_id={asset_id}, path={result.image_path})"
                    )

                    publish_event(
                        event_type="asset.created",
                        source_agent="orchestrator",
                        payload={
                            "asset_id": asset_id,
                            "task_id": event.task_id,
                            "image_path": result.image_path,
                            "product_type": approved_design_payload["product_type"],
                        },
                        task_id=event.task_id,
                    )

                    update_task_status(event.task_id, "asset_created")
                    mark_event_done(event.id)

                except Exception as e:
                    print(f"[Orchestrator] Asset generation failed for task {event.task_id}: {e}")
                    update_task_status(event.task_id, "asset_generation_failed")
                    mark_event_done(event.id)

            elif event.event_type == "asset.created":
                print(f"[Orchestrator] Asset created for task {event.task_id}")

                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload

                task_id = payload.get("task_id")
                asset_id = payload.get("asset_id")
                image_path = payload.get("image_path")
                product_type = payload.get("product_type")
                if not product_type:
                    raise ValueError(
                        f"asset.created event for task {event.task_id} is missing product_type — "
                        "cannot request a listing draft without it."
                    )

                publish_event(
                    event_type="listing.draft.requested",
                    source_agent="orchestrator",
                    payload={
                        "task_id": task_id,
                        "asset_id": asset_id,
                        "image_path": image_path,
                        "product_type": product_type,
                    },
                    task_id=task_id,
                )

                update_task_status(event.task_id, "listing_draft_requested")
                mark_event_done(event.id)

            elif event.event_type == "listing.draft.requested":
                print(f"[Orchestrator] Listing draft requested for task {event.task_id}")
                update_task_status(event.task_id, "running_listing_draft")
                handle_listing_draft(event)
                mark_event_done(event.id)

            elif event.event_type == "listing.draft.created":
                if event.task_id is None:
                    print(
                        f"[Orchestrator] WARNING: listing.draft.created event id={event.id} "
                        "has task_id=None — skipping (stale/orphan event)."
                    )
                    mark_event_done(event.id)
                    continue
                print(f"[Orchestrator] Listing draft created for task {event.task_id}")
                create_approval(event.task_id, "listing_draft")
                update_task_status(event.task_id, "awaiting_listing_approval")
                mark_event_done(event.id)

            elif event.event_type == "listing.approved":
                print(f"[Orchestrator] Listing approved for task {event.task_id}")
                update_task_status(event.task_id, "listing_approved")
                handle_printify(event)
                mark_event_done(event.id)

            elif event.event_type == "listing.rejected":
                print(f"[Orchestrator] Listing rejected for task {event.task_id} — requesting new draft")
                update_task_status(event.task_id, "listing_draft_rejected")

                # Look up the latest asset.created event for this task to recover
                # asset_id, image_path, and product_type for the regenerated draft request.
                db = SessionLocal()
                try:
                    asset_event = (
                        db.query(EventModel)
                        .filter(
                            EventModel.task_id == event.task_id,
                            EventModel.event_type == "asset.created",
                        )
                        .order_by(EventModel.id.desc())
                        .first()
                    )
                    if not asset_event or not asset_event.payload:
                        raise ValueError(
                            f"listing.rejected for task {event.task_id}: no asset.created event found — "
                            "cannot regenerate listing draft without asset context."
                        )
                    asset_payload = json.loads(asset_event.payload) if isinstance(asset_event.payload, str) else asset_event.payload
                finally:
                    db.close()

                regen_product_type = asset_payload.get("product_type")
                if not regen_product_type:
                    raise ValueError(
                        f"listing.rejected for task {event.task_id}: asset.created payload is missing "
                        "product_type — cannot regenerate listing draft."
                    )

                publish_event(
                    event_type="listing.draft.requested",
                    source_agent="orchestrator",
                    payload={
                        "task_id": event.task_id,
                        "asset_id": asset_payload.get("asset_id"),
                        "image_path": asset_payload.get("image_path"),
                        "product_type": regen_product_type,
                    },
                    task_id=event.task_id,
                )
                mark_event_done(event.id)

            elif event.event_type == "printify.product_created":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                printify_id = payload.get("printify_product_id", "?")
                print(
                    f"[Orchestrator] Printify product created for task {event.task_id} "
                    f"(printify_id={printify_id}) — publishing to Etsy via Printify"
                )
                update_task_status(event.task_id, "printify_product_created")
                handle_etsy_publish(event)
                mark_event_done(event.id)

            elif event.event_type == "etsy.listing_created":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                printify_id = payload.get("printify_product_id", "?")
                print(
                    f"[Orchestrator] Etsy listing created for task {event.task_id} "
                    f"(printify_product_id={printify_id})"
                )
                update_task_status(event.task_id, "etsy_listing_created")
                mark_event_done(event.id)

            elif event.event_type == "etsy.listing_failed":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                error = payload.get("error", "unknown")
                print(
                    f"[Orchestrator] Etsy listing publish failed for task {event.task_id}: {error}"
                )
                update_task_status(event.task_id, "etsy_listing_failed")
                mark_event_done(event.id)

            elif event.event_type == "printify.product_failed":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                error = payload.get("error", "unknown")
                print(
                    f"[Orchestrator] Printify product creation failed for task {event.task_id}: {error}"
                )
                update_task_status(event.task_id, "printify_product_failed")
                mark_event_done(event.id)

            elif event.event_type == "etsy.sale_received":
                # Post-sale stage: a paid Etsy order (real or seeded-test) arrived.
                # Drive Printify fulfillment. Real Printify order creation happens
                # ONLY here — never from listing creation or any earlier step.
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                print(
                    f"[Orchestrator] Etsy sale received for task {event.task_id} "
                    f"(receipt={payload.get('receipt_id')} origin={payload.get('origin')}) "
                    f"— creating Printify fulfillment order"
                )
                update_task_status(event.task_id, "etsy_sale_received")
                handle_printify_order(event)
                mark_event_done(event.id)

            elif event.event_type == "printify.order_created":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                print(
                    f"[Orchestrator] Printify fulfillment order created for task {event.task_id} "
                    f"(receipt={payload.get('receipt_id')} "
                    f"printify_order_id={payload.get('printify_order_id')})"
                )
                update_task_status(event.task_id, "printify_order_created")
                mark_event_done(event.id)

            elif event.event_type == "printify.order_failed":
                payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
                error = payload.get("error", "unknown")
                print(
                    f"[Orchestrator] Printify fulfillment order failed for task {event.task_id}: {error}"
                )
                update_task_status(event.task_id, "printify_order_failed")
                mark_event_done(event.id)

            elif event.event_type == "design.rejected":
                # Human in the loop: a rejected design goes back to the design
                # agent with the reviewer's reason, up to DESIGN_MAX_ATTEMPTS.
                rej = json.loads(event.payload) if isinstance(event.payload, str) else (event.payload or {})
                reason = rej.get("reason") or "No reason given"
                rejections = _count_events(event.task_id, "design.rejected")
                print(
                    f"[Orchestrator] Design rejected for task {event.task_id} "
                    f"(rejection {rejections} of {DESIGN_MAX_ATTEMPTS}). Reason: {reason}"
                )

                if rejections >= DESIGN_MAX_ATTEMPTS:
                    print(f"[Orchestrator] Design limit reached for task {event.task_id} — stopping run")
                    update_task_status(event.task_id, "design_rejected")
                    mark_event_done(event.id)
                    continue

                brief = dict(_research_brief_for_task(event.task_id) or {})
                if not brief:
                    print(f"[Orchestrator] No research brief found for task {event.task_id} — cannot redesign")
                    update_task_status(event.task_id, "design_rejected")
                    mark_event_done(event.id)
                    continue

                previous = _latest_event_payload(event.task_id, "design.completed")
                brief["revision_feedback"] = {
                    "attempt": rejections + 1,
                    "reason": reason,
                    "previous_concept": previous.get("selected_concept"),
                    "previous_prompt": previous.get("design_prompt"),
                }
                update_task_status(event.task_id, "running_design")
                handle_design(_SyntheticEvent(event.task_id, brief))
                mark_event_done(event.id)


def run_orchestrator():
    print("Orchestrator started...")
    while True:
        process_pending_events()
        time.sleep(2)


if __name__ == "__main__":
    run_orchestrator()
