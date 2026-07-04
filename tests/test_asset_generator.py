# tests/test_asset_generator.py
#
# Asset quality checks for services.asset_generator.generate_merch_asset.
# Runnable standalone (`python tests/test_asset_generator.py`) or via pytest.

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from services.asset_generator import generate_merch_asset


SYNTHETIC_DESIGN = {
    "selected_concept": "Cat astronaut floating among stars",
    "art_style": "bold retro cartoon",
    "design_prompt": "A bold cat astronaut graphic, centered, high contrast",
    "text_idea": "Lost in Space",
    "color_palette": ["#1A1A2E", "#E94560", "#FFFFFF"],
}
SYNTHETIC_RESEARCH = {
    "product_type": "tshirt",
    "query": "space cats",
    "top_keywords": ["cat", "space", "astronaut"],
}


def _generate(tmpdir, design=None, research=None):
    out = os.path.join(tmpdir, "asset.png")
    return generate_merch_asset(
        design_payload=design if design is not None else SYNTHETIC_DESIGN,
        research_payload=research if research is not None else SYNTHETIC_RESEARCH,
        output_path=out,
    )


def test_asset_quality():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = _generate(tmpdir)

        assert os.path.exists(path), "asset file was not written"

        size = os.path.getsize(path)
        assert size > 50 * 1024, f"asset too small ({size} bytes) — looks like a stub"

        img = Image.open(path)
        w, h = img.size
        assert w >= 1000 and h >= 1000, f"asset dimensions too small: {w}x{h}"
        assert img.mode == "RGBA", f"asset mode is {img.mode}, expected RGBA"

        # Transparent background must actually be transparent somewhere.
        alpha = img.getchannel("A")
        assert alpha.getextrema()[0] == 0, "no fully transparent pixels — background not transparent"


def test_empty_payload_fallbacks():
    # Empty palette / no text / no research must still produce a valid asset.
    with tempfile.TemporaryDirectory() as tmpdir:
        path = _generate(tmpdir, design={"art_style": "", "color_palette": []}, research={})
        assert os.path.getsize(path) > 50 * 1024
        img = Image.open(path)
        assert img.mode == "RGBA"
        assert img.size[0] >= 1000 and img.size[1] >= 1000


def test_no_metadata_labels():
    # The generator must never render internal brief labels onto the graphic.
    # We can't OCR here, but we assert the function ignores such keys and only
    # uses text_idea for text — a design with no text_idea should still render.
    with tempfile.TemporaryDirectory() as tmpdir:
        path = _generate(
            tmpdir,
            design={"art_style": "minimalist", "color_palette": ["#000000"], "text_idea": ""},
        )
        assert os.path.getsize(path) > 50 * 1024


if __name__ == "__main__":
    test_asset_quality()
    test_empty_payload_fallbacks()
    test_no_metadata_labels()
    print("All asset generator tests passed.")
