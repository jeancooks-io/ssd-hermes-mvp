# services/asset_generator.py
#
# Real merch asset generator for ShiftStudio (Hermes MVP).
#
# ── Inspection notes (Step A) ───────────────────────────────────────────────
# Asset creation flow (verified):
#   orchestrator.py  design.approved handler
#     -> agents/asset_agent.generate_design_asset(task_id, approved_design_payload)
#        (previously) base64-decoded PLACEHOLDER_PNG_BASE64  ── the STUB, a 1x1
#        transparent PNG in agents/asset_agent.py
#     -> asset_storage.save_asset(task_id, image_bytes, ...) writes the PNG under
#        ASSET_ROOT/task_<id>/design_<ts>.png plus a sibling .json metadata file
#     -> asset_repository.insert_asset_record(result) writes the `assets` DB row
#     -> orchestrator publishes asset.created {asset_id, task_id, image_path,
#        product_type}
# The contract (assets row + image_path + asset.created payload) is UNCHANGED by
# this module; only the pixels change from a 1x1 stub to a real graphic.
#
# Design payload shape (from agents/design_agent.py DESIGN_SCHEMA / design.completed):
#   selected_concept, art_style, design_prompt, text_idea, color_palette (list),
#   style_notes, audience, composition, product_type, query, negative_prompt
# Research payload shape (from agents/research_agent.py / research.completed):
#   product_type, query, audience, top_keywords (list), design_options,
#   recommended_option
# There is no explicit `niche` field; `query` is used as the niche accent source.
#
# ── Why the prior "design brief card" approach failed (Step B) ───────────────
# A readable brief card (AUDIENCE/PROMPT/PALETTE/STYLE NOTES sections) is internal
# documentation, not product artwork. A customer would see a spec sheet, and it
# cannot be printed on a garment. This module renders an actual print-ready
# graphic: a bold focal shape + optional slogan on a transparent RGBA canvas, and
# emits NO metadata/label text.

from __future__ import annotations

import math
import random
from typing import Any

from PIL import Image, ImageDraw, ImageFont

# Standard POD print canvas. 3000x3600 keeps memory reasonable while staying
# well above print-safe minimums for DTG apparel.
CANVAS_W = 3000
CANVAS_H = 3600

# High-contrast fallback palette used when color_palette is empty.
DEFAULT_PALETTE = ["#1A1A2E", "#E94560", "#FFFFFF"]

# Candidate bold fonts, in preference order. First existing one wins.
_FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]

# Named colors accepted in color_palette in addition to hex strings.
_NAMED_COLORS = {
    "black": (26, 26, 46),
    "white": (255, 255, 255),
    "red": (233, 69, 96),
    "blue": (15, 52, 96),
    "navy": (26, 26, 64),
    "green": (34, 139, 87),
    "yellow": (255, 209, 102),
    "orange": (255, 140, 66),
    "pink": (255, 105, 180),
    "purple": (108, 59, 170),
    "teal": (17, 138, 178),
    "gray": (99, 110, 114),
    "grey": (99, 110, 114),
    "cream": (245, 240, 225),
    "gold": (212, 175, 55),
}


def _parse_color(value: Any, fallback: tuple[int, int, int] = (26, 26, 46)) -> tuple[int, int, int]:
    """Parse a hex string ('#RRGGBB'/'RGB') or a color name into an RGB tuple."""
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        return (int(value[0]), int(value[1]), int(value[2]))
    if not isinstance(value, str):
        return fallback
    s = value.strip().lower()
    if s in _NAMED_COLORS:
        return _NAMED_COLORS[s]
    # Pull the color name out of a longer descriptor (e.g. "muted teal").
    for name, rgb in _NAMED_COLORS.items():
        if name in s:
            return rgb
    s = s.lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) == 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            return fallback
    return fallback


def _build_palette(color_palette: Any) -> list[tuple[int, int, int]]:
    raw = color_palette if isinstance(color_palette, list) and color_palette else DEFAULT_PALETTE
    parsed = [_parse_color(c) for c in raw]
    parsed = [c for c in parsed if c is not None]
    if not parsed:
        parsed = [_parse_color(c) for c in DEFAULT_PALETTE]
    return parsed


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size=size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # very old Pillow: no size kwarg
        return ImageFont.load_default()


def _shape_family(art_style: str) -> str:
    s = (art_style or "").lower()
    if any(k in s for k in ("minimal", "geometric", "vector", "clean")):
        return "geometric"
    if any(k in s for k in ("vintage", "retro", "distressed", "badge")):
        return "badge"
    if any(k in s for k in ("bold", "grunge", "splatter", "punk")):
        return "splatter"
    if any(k in s for k in ("anime", "cartoon", "comic", "manga")):
        return "burst"
    return "radial"


def _luminance(rgb: tuple[int, int, int]) -> float:
    r, g, b = rgb
    return 0.299 * r + 0.587 * g + 0.114 * b


def _highest_contrast(palette: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    """Pick the palette color furthest in luminance from mid-gray (most legible)."""
    return max(palette, key=lambda c: abs(_luminance(c) - 128))


def _draw_geometric(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, palette, rng) -> None:
    c0 = palette[0]
    c1 = palette[1 % len(palette)]
    c2 = palette[2 % len(palette)]
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=c0 + (255,))
    inner = int(r * 0.62)
    draw.rectangle([cx - inner, cy - inner, cx + inner, cy + inner], fill=c1 + (255,))
    bar_h = int(r * 0.22)
    draw.rectangle([cx - r, cy - bar_h // 2, cx + r, cy + bar_h // 2], fill=c2 + (255,))
    dot = int(r * 0.18)
    draw.ellipse([cx - dot, cy - dot, cx + dot, cy + dot], fill=c0 + (255,))


def _draw_badge(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, palette, rng) -> None:
    c0 = palette[0]
    c1 = palette[1 % len(palette)]
    c2 = palette[2 % len(palette)]
    points = []
    spikes = 24
    for i in range(spikes * 2):
        ang = math.pi * i / spikes
        rad = r if i % 2 == 0 else int(r * 0.82)
        points.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(points, fill=c0 + (255,))
    ring_r = int(r * 0.70)
    draw.ellipse([cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r], fill=c1 + (255,))
    ring_w = int(r * 0.06)
    inner_r = ring_r - ring_w
    draw.ellipse([cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r], fill=c2 + (255,))


def _draw_splatter(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, palette, rng) -> None:
    c0 = palette[0]
    c1 = palette[1 % len(palette)]
    points = []
    n = 14
    for i in range(n):
        ang = 2 * math.pi * i / n
        jitter = rng.uniform(0.55, 1.0)
        rad = r * jitter
        points.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(points, fill=c0 + (255,))
    # Scattered accent blobs approximate a splatter texture.
    for _ in range(18):
        ang = rng.uniform(0, 2 * math.pi)
        dist = rng.uniform(r * 0.5, r * 1.15)
        bx = cx + dist * math.cos(ang)
        by = cy + dist * math.sin(ang)
        br = rng.uniform(r * 0.02, r * 0.09)
        draw.ellipse([bx - br, by - br, bx + br, by + br], fill=c1 + (255,))


def _draw_burst(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, palette, rng) -> None:
    c0 = palette[0]
    c1 = palette[1 % len(palette)]
    c2 = palette[2 % len(palette)]
    rays = 16
    for i in range(rays):
        ang = 2 * math.pi * i / rays
        wa = 2 * math.pi / rays * 0.35
        p1 = (cx + r * math.cos(ang - wa), cy + r * math.sin(ang - wa))
        p2 = (cx + r * math.cos(ang + wa), cy + r * math.sin(ang + wa))
        draw.polygon([(cx, cy), p1, p2], fill=c1 + (255,))
    core = int(r * 0.55)
    draw.ellipse([cx - core, cy - core, cx + core, cy + core], fill=c0 + (255,))
    star = []
    pts = 5
    for i in range(pts * 2):
        ang = math.pi * i / pts - math.pi / 2
        rad = core * 0.9 if i % 2 == 0 else core * 0.4
        star.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(star, fill=c2 + (255,))


def _draw_radial(draw: ImageDraw.ImageDraw, cx: int, cy: int, r: int, palette, rng) -> None:
    c0 = palette[0]
    c1 = palette[1 % len(palette)]
    lines = 20
    for i in range(lines):
        ang = 2 * math.pi * i / lines
        ex = cx + r * math.cos(ang)
        ey = cy + r * math.sin(ang)
        draw.line([(cx, cy), (ex, ey)], fill=c1 + (255,), width=max(4, r // 60))
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=c1 + (255,), width=max(6, r // 40))
    core = int(r * 0.6)
    draw.ellipse([cx - core, cy - core, cx + core, cy + core], fill=c0 + (255,))


_SHAPE_DRAWERS = {
    "geometric": _draw_geometric,
    "badge": _draw_badge,
    "splatter": _draw_splatter,
    "burst": _draw_burst,
    "radial": _draw_radial,
}


def _draw_centered_text(
    canvas: Image.Image,
    text: str,
    color: tuple[int, int, int],
    center_x: int,
    top_y: int,
    max_width: int,
) -> None:
    """Render bold, wrapped, centered text with a subtle contrast outline."""
    text = " ".join(text.split()).upper()
    if not text:
        return
    draw = ImageDraw.Draw(canvas)

    # Shrink font until the longest word fits, then wrap greedily.
    font_size = 360
    font = _load_font(font_size)
    words = text.split(" ")

    def word_w(w: str, f) -> int:
        return int(draw.textlength(w, font=f))

    while font_size > 60:
        if max(word_w(w, font) for w in words) <= max_width:
            break
        font_size -= 20
        font = _load_font(font_size)

    lines: list[str] = []
    cur = ""
    for w in words:
        trial = (cur + " " + w).strip()
        if word_w(trial, font) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)

    ascent, descent = font.getmetrics()
    line_h = ascent + descent
    gap = int(line_h * 0.15)
    outline = max(3, font_size // 40)
    lum = _luminance(color)
    outline_color = (255, 255, 255) if lum < 128 else (26, 26, 46)

    y = top_y
    for line in lines:
        w = int(draw.textlength(line, font=font))
        x = center_x - w // 2
        draw.text(
            (x, y), line, font=font, fill=color + (255,),
            stroke_width=outline, stroke_fill=outline_color + (255,),
        )
        y += line_h + gap


def generate_merch_asset(
    design_payload: dict,
    research_payload: dict,
    output_path: str,
) -> str:
    """Generate a print-ready merch graphic PNG on a transparent RGBA canvas.

    Driven by design_payload (art_style, color_palette, text_idea, ...) and
    research_payload (query as niche accent). Writes to output_path and returns
    it. Contains only real design text (text_idea) — no metadata/brief labels.
    """
    design_payload = design_payload or {}
    research_payload = research_payload or {}

    art_style = design_payload.get("art_style", "") or ""
    text_idea = (design_payload.get("text_idea") or "").strip()
    palette = _build_palette(design_payload.get("color_palette"))
    niche = (research_payload.get("query") or design_payload.get("query") or "").strip()

    # Deterministic-per-concept randomness so a given brief renders consistently.
    seed_src = "|".join([
        str(design_payload.get("selected_concept", "")),
        art_style,
        str(design_payload.get("design_prompt", "")),
    ])
    rng = random.Random(seed_src or "shiftstudio")

    canvas = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    cx = CANVAS_W // 2
    has_text = bool(text_idea)
    # Lift the focal shape up a bit when there's a slogan beneath it.
    cy = int(CANVAS_H * (0.40 if has_text else 0.46))
    radius = int(min(CANVAS_W, CANVAS_H) * (0.30 if has_text else 0.34))

    family = _shape_family(art_style)
    _SHAPE_DRAWERS[family](draw, cx, cy, radius, palette, rng)

    if has_text:
        text_color = _highest_contrast(palette)
        top_y = int(CANVAS_H * 0.66)
        _draw_centered_text(
            canvas, text_idea, text_color,
            center_x=cx, top_y=top_y, max_width=int(CANVAS_W * 0.86),
        )

    # Optional subtle niche accent at the very bottom (low-alpha, small).
    if niche:
        accent_font = _load_font(90)
        accent_text = niche.upper()
        aw = int(draw.textlength(accent_text, font=accent_font))
        if aw <= int(CANVAS_W * 0.8):
            accent_rgb = palette[-1]
            overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
            odraw = ImageDraw.Draw(overlay)
            odraw.text(
                (cx - aw // 2, int(CANVAS_H * 0.93)),
                accent_text, font=accent_font, fill=accent_rgb + (110,),
            )
            canvas = Image.alpha_composite(canvas, overlay)

    canvas.save(output_path, format="PNG")
    return output_path
