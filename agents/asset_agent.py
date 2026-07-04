# asset_agent.py
#
# Generates a styled graphic design card from an approved design brief.
#
# Output: a real PNG (2400×2400 px) composed from:
#   - selected_concept  (large headline)
#   - art_style / style_notes (sub-headline)
#   - design_prompt (body text, word-wrapped)
#   - color_palette swatches (if present)
#   - product_type + query watermark footer
#
# This replaces the 1×1 placeholder stub with a deterministic graphic
# generator that requires no external API calls and preserves the full
# contract: same function signature, same AssetGenerationResult dataclass,
# same asset.created event, same DB row.
#
# A future step can swap generate_design_asset() internals for an
# image-model API call without touching the orchestrator or downstream code.

from __future__ import annotations

import io
import textwrap
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from asset_storage import save_asset, SavedAsset

# ── canvas constants ─────────────────────────────────────────────────────────
CANVAS_SIZE   = 2400           # square canvas (standard POD safe-print area)
BG_COLOR      = (18, 18, 24)   # near-black background
ACCENT_COLOR  = (255, 200, 0)  # gold accent (headline)
BODY_COLOR    = (220, 220, 220) # light grey body text
DIM_COLOR     = (120, 120, 130) # dimmer text for labels/footer
SWATCH_SIZE   = 80             # px per color swatch square
SWATCH_GAP    = 16
MARGIN        = 120            # left/right page margin
MODEL_TAG     = "graphic-card-v1"


# ── colour parsing ───────────────────────────────────────────────────────────
_CSS_NAMES: dict[str, tuple[int, int, int]] = {
    "red": (220, 50, 50), "blue": (50, 100, 220), "green": (50, 180, 80),
    "yellow": (240, 210, 50), "orange": (240, 140, 40), "purple": (140, 60, 200),
    "pink": (230, 110, 160), "white": (255, 255, 255), "black": (20, 20, 20),
    "grey": (150, 150, 150), "gray": (150, 150, 150), "brown": (140, 90, 50),
    "cyan": (50, 200, 220), "magenta": (220, 50, 190), "navy": (30, 50, 130),
    "teal": (50, 160, 160), "gold": (212, 175, 55), "silver": (192, 192, 192),
    "cream": (255, 250, 220), "beige": (245, 230, 200), "maroon": (128, 0, 0),
    "olive": (128, 128, 0), "coral": (255, 127, 80), "indigo": (75, 0, 130),
    "violet": (238, 130, 238), "lime": (50, 200, 50), "crimson": (220, 20, 60),
}

def _parse_color(raw: str) -> tuple[int, int, int] | None:
    """Best-effort parse of a color descriptor into an RGB tuple."""
    raw = raw.strip().lower()
    # exact CSS name match
    if raw in _CSS_NAMES:
        return _CSS_NAMES[raw]
    # hex #RRGGBB or #RGB
    if raw.startswith("#"):
        h = raw.lstrip("#")
        try:
            if len(h) == 6:
                return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
            if len(h) == 3:
                return (int(h[0]*2, 16), int(h[1]*2, 16), int(h[2]*2, 16))
        except ValueError:
            return None
    # fuzzy: scan description for a known color word
    for name, rgb in _CSS_NAMES.items():
        if name in raw:
            return rgb
    return None


# ── font loader ──────────────────────────────────────────────────────────────
def _load_font(size: int) -> ImageFont.ImageFont:
    """Load a bundled TrueType font, falling back to PIL default."""
    for path in [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ]:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    return ImageFont.load_default()


# ── text helper ──────────────────────────────────────────────────────────────
def _draw_wrapped(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: int,
    y: int,
    font: ImageFont.ImageFont,
    fill: tuple[int, int, int],
    max_width: int,
    line_spacing: int = 8,
) -> int:
    """Draw word-wrapped text; return the y-coordinate after the last line."""
    if not text:
        return y
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        test = (current + " " + word).strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] <= max_width:
            current = test
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    for line in lines:
        draw.text((x, y), line, font=font, fill=fill)
        bbox = draw.textbbox((x, y), line, font=font)
        y += (bbox[3] - bbox[1]) + line_spacing
    return y


# ── main builder ─────────────────────────────────────────────────────────────
def build_design_prompt(approved_design_payload: dict[str, Any]) -> tuple[str, str]:
    """Build/return the design_prompt and negative_prompt strings."""
    product_type = approved_design_payload.get("product_type", "tshirt")
    query        = approved_design_payload.get("query", "")
    concept      = approved_design_payload.get("selected_concept", "")
    art_style    = approved_design_payload.get("art_style", "")
    style_notes  = approved_design_payload.get("style_notes", "")
    audience     = approved_design_payload.get("audience", "")
    existing     = approved_design_payload.get("design_prompt", "").strip()

    if existing:
        prompt = existing
    else:
        parts = [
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
        prompt = ", ".join([p for p in parts if p])

    negative_prompt = approved_design_payload.get(
        "negative_prompt",
        "mockup, shirt photo, model wearing shirt, watermark, blurry details, "
        "low contrast, background scene, extra text artifacts",
    )
    return prompt, negative_prompt


def _build_graphic(approved_design_payload: dict[str, Any]) -> bytes:
    """
    Render a 2400×2400 design brief card as PNG bytes.

    Layout (top → bottom):
      MARGIN        top padding
      ── concept headline (large gold)
      ── art style / style notes (medium grey)
      ── divider line
      ── design_prompt body (small light)
      ── color palette swatches  (if color_palette is present)
      ── footer: product_type | query | audience
    """
    w = h = CANVAS_SIZE
    img  = Image.new("RGB", (w, h), BG_COLOR)
    draw = ImageDraw.Draw(img)
    usable_w = w - 2 * MARGIN

    # fonts
    f_huge   = _load_font(120)
    f_large  = _load_font(72)
    f_medium = _load_font(52)
    f_small  = _load_font(38)
    f_tiny   = _load_font(30)

    concept    = approved_design_payload.get("selected_concept", "Design Concept").strip() or "Design Concept"
    art_style  = approved_design_payload.get("art_style", "").strip()
    style_notes= approved_design_payload.get("style_notes", "").strip()
    prompt_txt = approved_design_payload.get("design_prompt", "").strip()
    palette    = approved_design_payload.get("color_palette", [])
    product    = approved_design_payload.get("product_type", "tshirt").strip()
    query      = approved_design_payload.get("query", "").strip()
    audience   = approved_design_payload.get("audience", "").strip()
    text_idea  = approved_design_payload.get("text_idea", "").strip()

    y = MARGIN

    # ── label ──────────────────────────────────────────────────────────────
    label = f"DESIGN BRIEF  ·  {product.upper()}"
    draw.text((MARGIN, y), label, font=f_tiny, fill=DIM_COLOR)
    y += 50

    # ── concept headline ───────────────────────────────────────────────────
    # wrap long concepts
    y = _draw_wrapped(draw, concept.upper(), MARGIN, y, f_huge, ACCENT_COLOR, usable_w, 12)
    y += 30

    # ── art style sub-line ─────────────────────────────────────────────────
    if art_style:
        style_line = art_style
        if style_notes:
            style_line += f"  ·  {style_notes}"
        y = _draw_wrapped(draw, style_line, MARGIN, y, f_medium, BODY_COLOR, usable_w, 8)
        y += 20

    # ── text / slogan idea ─────────────────────────────────────────────────
    if text_idea and text_idea.lower() not in ("n/a", "none", "no text"):
        draw.text((MARGIN, y), "SLOGAN IDEA:", font=f_tiny, fill=DIM_COLOR)
        y += 36
        y = _draw_wrapped(draw, f'"{text_idea}"', MARGIN, y, f_large, ACCENT_COLOR, usable_w, 8)
        y += 28

    # ── horizontal divider ─────────────────────────────────────────────────
    draw.line([(MARGIN, y), (w - MARGIN, y)], fill=DIM_COLOR, width=2)
    y += 32

    # ── design prompt body ─────────────────────────────────────────────────
    if prompt_txt:
        draw.text((MARGIN, y), "DESIGN PROMPT:", font=f_tiny, fill=DIM_COLOR)
        y += 40
        y = _draw_wrapped(draw, prompt_txt, MARGIN, y, f_small, BODY_COLOR, usable_w, 6)
        y += 32

    # ── color swatches ─────────────────────────────────────────────────────
    if palette:
        draw.text((MARGIN, y), "COLOR PALETTE:", font=f_tiny, fill=DIM_COLOR)
        y += 40
        sx = MARGIN
        swatch_row_y = y
        for raw_color in palette[:10]:
            rgb = _parse_color(str(raw_color))
            if rgb is None:
                rgb = (80, 80, 90)
            draw.rectangle(
                [(sx, swatch_row_y), (sx + SWATCH_SIZE, swatch_row_y + SWATCH_SIZE)],
                fill=rgb,
                outline=(255, 255, 255),
                width=2,
            )
            # label under swatch
            short_label = str(raw_color)[:12]
            draw.text((sx, swatch_row_y + SWATCH_SIZE + 4), short_label, font=f_tiny, fill=DIM_COLOR)
            sx += SWATCH_SIZE + SWATCH_GAP
        y = swatch_row_y + SWATCH_SIZE + 50
        y += 32

    # ── audience note ──────────────────────────────────────────────────────
    if audience:
        draw.text((MARGIN, y), "AUDIENCE:", font=f_tiny, fill=DIM_COLOR)
        y += 36
        y = _draw_wrapped(draw, audience, MARGIN, y, f_small, BODY_COLOR, usable_w, 6)
        y += 24

    # ── footer bar ─────────────────────────────────────────────────────────
    footer_h = 90
    draw.rectangle([(0, h - footer_h), (w, h)], fill=(10, 10, 16))
    footer_text = f"{product}  ·  {query}" if query else product
    # truncate to fit
    max_chars = 90
    if len(footer_text) > max_chars:
        footer_text = footer_text[:max_chars - 1] + "…"
    draw.text(
        (MARGIN, h - footer_h + (footer_h - 36) // 2),
        footer_text,
        font=f_small,
        fill=DIM_COLOR,
    )

    # ── watermark corner ──────────────────────────────────────────────────
    draw.text((w - MARGIN - 200, h - footer_h + (footer_h - 30) // 2),
              "ShiftStudio", font=f_tiny, fill=(60, 60, 70))

    # ── serialise to PNG bytes ─────────────────────────────────────────────
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=False, compress_level=1)
    return buf.getvalue()


# ── public interface (unchanged signature) ───────────────────────────────────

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


def generate_design_asset(
    task_id: int,
    approved_design_payload: dict[str, Any],
) -> AssetGenerationResult:
    prompt, negative_prompt = build_design_prompt(approved_design_payload)

    image_bytes = _build_graphic(approved_design_payload)

    saved: SavedAsset = save_asset(
        task_id=task_id,
        image_bytes=image_bytes,
        ext="png",
        metadata={
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "model": MODEL_TAG,
            "source_payload": approved_design_payload,
        },
    )

    return AssetGenerationResult(
        task_id=task_id,
        prompt=prompt,
        negative_prompt=negative_prompt,
        model=MODEL_TAG,
        storage_provider=saved.storage_provider,
        image_path=saved.image_path,
        metadata_path=saved.metadata_path,
        mime_type=saved.mime_type,
        size_bytes=saved.size_bytes,
        created_at=saved.created_at,
        metadata=saved.metadata,
    )
