import json
import os
import requests
from dotenv import load_dotenv
from bus import publish_event

load_dotenv()

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_MODEL = os.getenv("OPENROUTER_MODEL", "openai/gpt-4.1-mini")

RESEARCH_SCHEMA = {
    "name": "research_brief",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "product_type": {"type": "string"},
            "audience": {"type": "string"},
            "top_keywords": {
                "type": "array",
                "items": {"type": "string"}
            },
            "design_options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "score": {"type": "integer"},
                        "reason": {"type": "string"},
                        "visual_direction": {"type": "string"}
                    },
                    "required": ["name", "score", "reason", "visual_direction"],
                    "additionalProperties": False
                }
            },
            "recommended_option": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "reason": {"type": "string"}
                },
                "required": ["name", "reason"],
                "additionalProperties": False
            }
        },
        "required": [
            "query",
            "product_type",
            "audience",
            "top_keywords",
            "design_options",
            "recommended_option"
        ],
        "additionalProperties": False
    }
}

def handle_research(event):
    payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
    product_type = payload.get("product_type", "tshirt")
    query = payload.get("query") or payload.get("topic") or payload.get("product_type", "tshirt")

    prompt = f"""
You are a product research agent for a print-on-demand Etsy business.

You will receive two separate inputs:
- product_type: {product_type}
- query: {query}

Rules:
1. Copy product_type exactly as provided. Do not rewrite it.
2. Copy query exactly as provided in the query field.
3. Do not merge product_type and query.
4. Build the rest of the response around those fixed inputs.
5. Return exactly 3 design_options.
6. Scores must be integers from 1 to 10.

Return a structured research brief for a future design agent.
Focus on:
- target audience
- relevant keywords
- 3 strong design directions
- 1 recommended option

Design directions should be practical for print-on-demand artwork.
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
                {"role": "system", "content": "You return only structured research briefs."},
                {"role": "user", "content": prompt}
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": RESEARCH_SCHEMA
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

    print(f"[Research Agent] Completed research for task {event.task_id}")

    publish_event(
        event_type="research.completed",
        source_agent="research_agent",
        payload=result,
        task_id=event.task_id
    )