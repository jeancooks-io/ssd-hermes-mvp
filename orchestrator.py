import json
import time
from bus import get_pending_events, mark_event_done, publish_event
from agents.research_agent import handle_research
from agents.design_agent import handle_design
from task_utils import update_task_status
from approval_utils import create_approval
from agents.asset_agent import generate_design_asset
from agents.etsy_agent import handle_listing_draft
from asset_repository import insert_asset_record
from db import SessionLocal
from models import Event as EventModel


def process_pending_events():
        events = get_pending_events()

        for event in events:
            if event.event_type == "pipeline.start":
                print(f"[Orchestrator] Handling pipeline.start for task {event.task_id}")
                update_task_status(event.task_id, "running_research")
                handle_research(event)
                mark_event_done(event.id)

            elif event.event_type == "research.completed":
                print(f"[Orchestrator] Research completed for task {event.task_id}")
                update_task_status(event.task_id, "running_design")
                handle_design(event)
                mark_event_done(event.id)

            elif event.event_type == "design.completed":
                print(f"[Orchestrator] Design completed for task {event.task_id}")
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

                    approved_design_payload = {
                        "product_type": product_type,
                        "query": payload.get("query", ""),
                        "selected_concept": payload.get("selected_concept", ""),
                        "art_style": payload.get("art_style", ""),
                        "style_notes": payload.get("style_notes", ""),
                        "audience": payload.get("audience", ""),
                        "design_prompt": payload.get("design_prompt", ""),
                        "negative_prompt": payload.get("negative_prompt", ""),
                    }

                    result = generate_design_asset(
                        task_id=event.task_id,
                        approved_design_payload=approved_design_payload,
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
                print(f"[Orchestrator] Listing draft created for task {event.task_id}")
                create_approval(event.task_id, "listing_draft")
                update_task_status(event.task_id, "awaiting_listing_approval")
                mark_event_done(event.id)

            elif event.event_type == "listing.approved":
                print(f"[Orchestrator] Listing approved for task {event.task_id}")
                update_task_status(event.task_id, "listing_approved")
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

            elif event.event_type == "design.rejected":
                print(f"[Orchestrator] Design rejected for task {event.task_id}")
                update_task_status(event.task_id, "design_rejected")
                mark_event_done(event.id)


def run_orchestrator():
    print("Orchestrator started...")
    while True:
        process_pending_events()
        time.sleep(2)


if __name__ == "__main__":
    run_orchestrator()