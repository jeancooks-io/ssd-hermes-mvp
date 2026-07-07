# config.py
#
# Centralized filesystem/config constants for ShiftStudio (Hermes MVP).
#
# Scope of this module (intentionally narrow):
# - primary SQLite database path/URL
# - generated asset storage root
#
# This module does NOT change any existing values or resolution behavior.
# It only centralizes constants that were previously computed inline in
# db.py, asset_repository.py, and asset_storage.py.

import os
from pathlib import Path

# Anchor for paths that were previously resolved relative to a specific
# file's location (e.g. asset_repository.py's DB_PATH). Using the location
# of this config.py file preserves the same resolved path today, since
# config.py lives in the same directory those files did.
PROJECT_ROOT = Path(__file__).resolve().parent

# SQLAlchemy connection string used by db.py. Same env var and default as
# before: sqlite:///shiftstudio.db (relative to process working directory).
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///shiftstudio.db")

# Absolute path to the same SQLite file, used by asset_repository.py's raw
# sqlite3 connection. Matches asset_repository.py's prior computation of
# Path(__file__).resolve().parent / "shiftstudio.db".
SQLITE_DB_PATH = PROJECT_ROOT / "shiftstudio.db"

# Root directory for generated design assets, used by asset_storage.py.
# Same env var and default as before: ./storage/generated_assets, resolved
# relative to the process working directory (NOT anchored to PROJECT_ROOT,
# to preserve current runtime behavior exactly).
ASSET_ROOT = Path(os.getenv("ASSET_ROOT", "./storage/generated_assets"))

# ── Printify ──────────────────────────────────────────────────────────────────
# PRINTIFY_API_KEY must be set in the environment.
# The Printify client will raise PrintifyConfigError at init if it is missing.
PRINTIFY_API_KEY = os.getenv("PRINTIFY_API_KEY")

# PRINTIFY_SHOP_ID is optional; if set it overrides auto-discovery.
# Leave unset initially — the client will call /shops.json and auto-select
# the single connected store. Only set this if you ever have multiple stores.
PRINTIFY_SHOP_ID = os.getenv("PRINTIFY_SHOP_ID")
