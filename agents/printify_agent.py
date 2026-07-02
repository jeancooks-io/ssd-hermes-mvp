import json
from bus import publish_event

def handle_printify(event):
    payload = json.loads(event.payload)

    result = {
        "product_type": "unisex heavy cotton tee",
        "provider": "printify-placeholder-provider",
        "pricing": {
            "cost": 12.50,
            "sale_price": 24.99
        },
        "mockup_style": "front flat + lifestyle",
        "design_concept": payload["design_concept"]
    }

    print(f"[Printify Agent] Prepared product from: {payload}")

    publish_event(
        event_type="printify.product_ready",
        source_agent="printify_agent",
        payload=result,
        task_id=event.task_id
    )
