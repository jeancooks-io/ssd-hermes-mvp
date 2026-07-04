# asset_agent.py
from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from asset_storage import save_asset, SavedAsset
from services.asset_generator import generate_merch_asset


# Model identifier persisted on the asset row / metadata. Replaces the old
# "stub-placeholder-v1" now that a real Pillow-based graphic is produced.
ASSET_MODEL = "pillow-merch-v1"


@dataclass
class AssetGenerationResult:
    task_id: int
    prompt: str
    negative_prompt: str
    model: str
    storage_provider: str
    image_path: str
    metadata_path: str
    mime_type: str
    size_bytes: int
    created_at: str
    metadata: dict[str, Any]


def build_design_prompt(approved_design_payload: dict[str, Any]) -> tuple[str, str]:
    product_type = approved_design_payload.get("product_type", "tshirt")
    query = approved_design_payload.get("query", "")
    concept = approved_design_payload.get("selected_concept", "")
    art_style = approved_design_payload.get("art_style", "")
    style_notes = approved_design_payload.get("style_notes", "")
    audience = approved_design_payload.get("audience", "")
    existing_design_prompt = approved_design_payload.get("design_prompt", "").strip()

    if existing_design_prompt:
        prompt = existing_design_prompt
    else:
        prompt_parts = [
            f"Create a print-ready {product_type} graphic design",
            f"based on the theme: {query}" if query else "",
            f"concept: {concept}" if concept else "",
            f"art style: {art_style}" if art_style else "",
            f"style notes: {style_notes}" if style_notes else "",
            f"audience: {audience}" if audience else "",
            "transparent background",
            "center composition",
            "bold readable layout",
            "merch-friendly illustration",
            "high contrast",
        ]
        prompt = ", ".join([p for p in prompt_parts if p])

    negative_prompt = approved_design_payload.get(
        "negative_prompt",
        "mockup, shirt photo, model wearing shirt, watermark, blurry details, low contrast, background scene, extra text artifacts"
    )

    return prompt, negative_prompt


def generate_design_asset(
    task_id: int,
    approved_design_payload: dict[str, Any],
    research_payload: dict[str, Any] | None = None,
) -> AssetGenerationResult:
    prompt, negative_prompt = build_design_prompt(approved_design_payload)
    research_payload = research_payload or {}

    # Render the real merch graphic to a temp PNG, then hand the bytes to
    # save_asset so the storage layout, DB row, and asset.created contract stay
    # exactly as before (only the pixels change from the old 1x1 stub).
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        generate_merch_asset(
            design_payload=approved_design_payload,
            research_payload=research_payload,
            output_path=tmp_path,
        )
        image_bytes = Path(tmp_path).read_bytes()
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    saved: SavedAsset = save_asset(
        task_id=task_id,
        image_bytes=image_bytes,
        ext="png",
        metadata={
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "model": ASSET_MODEL,
            "source_payload": approved_design_payload,
        },
    )

    return AssetGenerationResult(
        task_id=task_id,
        prompt=prompt,
        negative_prompt=negative_prompt,
        model=ASSET_MODEL,
        storage_provider=saved.storage_provider,
        image_path=saved.image_path,
        metadata_path=saved.metadata_path,
        mime_type=saved.mime_type,
        size_bytes=saved.size_bytes,
        created_at=saved.created_at,
        metadata=saved.metadata,
    )