import json
from bus import publish_event
from task_utils import update_task_status
from approval_utils import create_approval

def handle_etsy_publish(event):
    payload = json.loads(event.payload)

    result = {
        "listing_title": f"{payload['design_concept']} | Trendy Graphic Tee",
        "description": "Draft Etsy listing generated from the Printify-ready product package.",
        "tags": [
            "graphic tee",
            "trendy shirt",
            "gift idea",
            "statement tee",
            "unisex tshirt"
        ],
        "status": "draft_ready"
    }

    print(f"[Etsy Agent] Created Etsy draft from: {payload}")

    update_task_status(event.task_id, "awaiting_approval")
    approval_id = create_approval(event.task_id, "etsy_publish")

    print(f"[Etsy Agent] Approval requested for task {event.task_id}, approval ID {approval_id}")

    publish_event(
        event_type="etsy.draft_ready",
        source_agent="etsy_agent",
        payload=result,
        task_id=event.task_id
    )
