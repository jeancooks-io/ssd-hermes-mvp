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

# ── Etsy Open API v3 (live receipt polling) ──────────────────────────────────
# These are ONLY needed by the live receipt poller (etsy_receipt_poller.py).
# The seeded/dry-run path and Printify publishing do NOT require them, so an
# install with no Etsy credentials still works exactly as before.
#
# Hermes does NOT implement Etsy's OAuth authorization/refresh flow — it reads
# an already-obtained OAuth2 access token from the environment. Obtain these
# once on the VPS (Etsy developer app + OAuth consent) and export them:
#   ETSY_API_KEY       — your Etsy app keystring (sent as the x-api-key header)
#   ETSY_ACCESS_TOKEN  — a valid OAuth2 bearer token with transactions_r scope
#   ETSY_SHOP_ID       — numeric shop id of the connected Etsy shop
ETSY_API_KEY = os.getenv("ETSY_API_KEY")
ETSY_ACCESS_TOKEN = os.getenv("ETSY_ACCESS_TOKEN")
ETSY_SHOP_ID = os.getenv("ETSY_SHOP_ID")

# Seconds between live receipt polls. Matches the lightweight loop cadence of
# the rest of Hermes (orchestrator sleeps 2s; the poller does real network I/O
# so it defaults to a calmer interval, overridable via env).
ETSY_POLL_INTERVAL_SECONDS = int(os.getenv("ETSY_POLL_INTERVAL_SECONDS", "60"))

# ── Niche failure cooldown ────────────────────────────────────────────────────
# How many days a previously-failed niche stays on cooldown before niche
# discovery is allowed to research it again. Single source of truth: all cooldown
# filtering reads this value (no hardcoded 90 elsewhere). Override via env var
# NICHE_FAILURE_COOLDOWN_DAYS.
NICHE_FAILURE_COOLDOWN_DAYS = int(os.getenv("NICHE_FAILURE_COOLDOWN_DAYS", "90"))
