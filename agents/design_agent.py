import json
import os
import requests
from dotenv import load_dotenv
from bus import publish_event


load_dotenv()


OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4.1-mini")


DESIGN_SCHEMA = {
    "name": "design_brief",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "product_type": {"type": "string"},
            "query": {"type": "string"},
            "selected_concept": {"type": "string"},
            "design_rationale": {"type": "string"},
            "art_style": {"type": "string"},
            "style_notes": {"type": "string"},
            "audience": {"type": "string"},
            "color_palette": {
                "type": "array",
                "items": {"type": "string"}
            },
            "composition": {"type": "string"},
            "text_idea": {"type": "string"},
            "design_prompt": {"type": "string"},
            "negative_prompt": {"type": "string"}
        },
        "required": [
            "product_type",
            "query",
            "selected_concept",
            "design_rationale",
            "art_style",
            "style_notes",
            "audience",
            "color_palette",
            "composition",
            "text_idea",
            "design_prompt",
            "negative_prompt"
        ],
        "additionalProperties": False
    }
}


def _validate_design_result(result: dict) -> None:
    required_fields = DESIGN_SCHEMA["schema"]["required"]
    missing = [field for field in required_fields if field not in result]
    if missing:
        raise ValueError(f"Design brief missing required fields: {missing}")

    if not isinstance(result["color_palette"], list):
        raise ValueError("color_palette must be a list")

    if len(result["color_palette"]) == 0:
        raise ValueError("color_palette must not be empty")


def handle_design(event):
    payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload

    product_type = payload["product_type"]
    query = payload["query"]
    audience = payload["audience"]
    top_keywords = payload["top_keywords"]
    design_options = payload["design_options"]
    recommended_option = payload["recommended_option"]
    revision_feedback = payload.get("revision_feedback")

    prompt = f"""
You are a design planning agent for a print-on-demand Etsy business.

You are given a structured research brief and must return only a valid JSON object that matches the provided schema exactly.

Fixed inputs:
- product_type: {product_type}
- query: {query}

Audience:
{audience}

Top keywords:
{json.dumps(top_keywords)}

Design options:
{json.dumps(design_options)}

Recommended option:
{json.dumps(recommended_option)}

Instructions for each required field:
- product_type: copy exactly as provided.
- query: copy exactly as provided.
- selected_concept: choose the strongest commercial concept, usually based on the recommended option.
- design_rationale: explain briefly why this concept fits the search intent and product.
- art_style: describe the overall visual style, for example vintage cartoon, distressed retro, minimalist vector, bold typographic.
- style_notes: give practical design direction for a future image-generation or design execution step; mention line quality, level of detail, contrast, print suitability, and overall visual treatment.
- audience: describe the likely buyer or recipient in one concise sentence, using the provided audience context.
- color_palette: return a short list of colors or color descriptors suitable for the design.
- composition: describe the layout of the design on the shirt.
- text_idea: provide the main text or slogan idea if relevant; if the design should be text-light, say so clearly.
- design_prompt: write a strong image-generation/design-execution prompt for creating the graphic itself, not a shirt mockup.
- negative_prompt: describe what to avoid in generation, such as mockups, models, watermarks, background scenes, blurry details, messy text, low contrast.

Rules:
1. Return only valid JSON matching the schema exactly.
2. Do not include markdown or commentary.
3. Optimize for print-on-demand apparel.
4. Keep the design commercially usable and visually clear.
5. The design_prompt must describe the graphic asset itself, not a product mockup.
6. The negative_prompt must explicitly exclude shirt mockups, people, backgrounds, and watermarks.
7. Before returning, verify that all required fields are present and correctly typed.
"""

    if revision_feedback:
        prompt += f"""
Revision request (attempt {revision_feedback.get("attempt")}):
The human reviewer rejected the previous design.
- Previous concept: {revision_feedback.get("previous_concept") or "unknown"}
- Previous design prompt: {revision_feedback.get("previous_prompt") or "unknown"}
- Reviewer's reason: {revision_feedback.get("reason")}
Create a new design brief that directly addresses the reviewer's reason. Do not repeat the rejected concept.
"""

    response = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json"
        },
        json={
            "model": OPENROUTER_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": "You return only structured design briefs as valid JSON matching the schema exactly."
                },
                {"role": "user", "content": prompt}
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": DESIGN_SCHEMA
            }
        },
        timeout=60
    )

    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"]["content"]

    if isinstance(content, str):
        result = json.loads(content)
    else:
        result = content

    result["product_type"] = product_type
    result["query"] = query
    result["audience"] = result.get("audience") or audience

    _validate_design_result(result)

    print(f"[Design Agent] Created design brief for task {event.task_id}")

    publish_event(
        event_type="design.completed",
        source_agent="design_agent",
        payload=result,
        task_id=event.task_id
    )