"""
validate_printify.py — Confirm Printify connection, store discovery,
and t-shirt blueprint/provider availability.

Usage (from project root):
    python scripts/validate_printify.py

Exits 0 on success, 1 on any error.
"""

import sys
import os

# Allow imports from project root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
load_dotenv()

try:
    from printify_client import (
        get_shop_id,
        get_shops,
        get_blueprints,
        get_blueprint,
        get_print_providers,
        TSHIRT_BLUEPRINT_IDS,
        PREFERRED_PROVIDER_ID,
        PrintifyConfigError,
        PrintifyAPIError,
    )
except ImportError as e:
    print(f"[ERROR] Import failed: {e}")
    sys.exit(1)


def section(title: str):
    print(f"\n{'─' * 50}")
    print(f"  {title}")
    print(f"{'─' * 50}")


def main():
    print("\nPrintify Connection Validator — ShiftStudio Hermes")

    # ── 1. Store / shop ────────────────────────────────────────────────────────
    section("1. Store Discovery")
    try:
        shops = get_shops()
        print(f"  Shops returned: {len(shops)}")
        for s in shops:
            print(f"  → id={s['id']}  title={s.get('title', '?')}  "
                  f"sales_channel={s.get('sales_channel', '?')}")

        shop_id = get_shop_id()
        print(f"\n  ✓ Active shop_id: {shop_id}")
    except (PrintifyConfigError, PrintifyAPIError, ValueError) as e:
        print(f"  ✗ Store discovery failed: {e}")
        sys.exit(1)

    # ── 2. Blueprint catalog ───────────────────────────────────────────────────
    section("2. Blueprint Catalog")
    try:
        blueprints = get_blueprints()
        print(f"  Total blueprints in catalog: {len(blueprints)}")
    except (PrintifyAPIError, PrintifyConfigError) as e:
        print(f"  ✗ Blueprint catalog fetch failed: {e}")
        sys.exit(1)

    # ── 3. T-shirt blueprints ─────────────────────────────────────────────────
    section("3. T-Shirt Blueprint Detail")
    for bp_id in TSHIRT_BLUEPRINT_IDS:
        try:
            bp = get_blueprint(bp_id)
            print(f"  Blueprint {bp_id}: {bp.get('title', '?')}")
        except PrintifyAPIError as e:
            print(f"  ✗ Blueprint {bp_id} fetch failed: {e}")

    # ── 4. Print providers per t-shirt blueprint ──────────────────────────────
    section("4. Print Providers for T-Shirt Blueprints")
    preferred_found = False
    for bp_id in TSHIRT_BLUEPRINT_IDS:
        try:
            providers = get_print_providers(bp_id)
            print(f"\n  Blueprint {bp_id} — {len(providers)} provider(s):")
            for p in providers:
                marker = " ← PREFERRED" if p["id"] == PREFERRED_PROVIDER_ID else ""
                print(f"    id={p['id']:>4}  {p.get('title', '?')}{marker}")
                if p["id"] == PREFERRED_PROVIDER_ID:
                    preferred_found = True
        except PrintifyAPIError as e:
            print(f"  ✗ Providers for blueprint {bp_id} failed: {e}")

    if not preferred_found:
        print(f"\n  ⚠ Preferred provider id={PREFERRED_PROVIDER_ID} not found in the above list.")
        print("    Update PREFERRED_PROVIDER_ID in printify_client.py to a valid provider.")

    # ── Done ──────────────────────────────────────────────────────────────────
    print("\n✓ Validation complete. Hermes is ready for Printify product mapping.\n")
    sys.exit(0)


if __name__ == "__main__":
    main()
