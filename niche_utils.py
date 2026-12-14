"""niche_utils.py
=================
Shared helpers for niche failure history + cooldown filtering.

Provides:
- normalize_niche_key: canonical, deterministic normalizer for niche text so
  near-duplicates that differ only in case/punctuation/spacing collapse to the
  same key (no fuzzy/ML matching — genuinely different phrasing stays distinct).
- record_niche_failure: idempotent insert into niche_failures (IntegrityError on
  a duplicate is caught, rolled back, and skipped — never crashes the pipeline).
- get_blocked_niche_keys: read back the niche_failures rows for a product_type
  whose niche_key is in a candidate set and is still within the cooldown window.

All reads and writes of niche_failures go through normalize_niche_key so the key
used to write a failure matches the key used to filter later.
"""

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from models import NicheFailure

# Anything that is not a letter, digit, or whitespace is treated as a separator.
_PUNCT_RE = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WS_RE = re.compile(r"\s+")


def normalize_niche_key(text: str) -> str:
    """Normalize raw niche text into a stable niche_key.

    Steps: lowercase → strip punctuation → collapse whitespace → trim.

    Deterministic and simple by design. Near-duplicates differing only in case,
    punctuation, or spacing collapse to the same key; genuinely different
    phrasing remains distinct.
    """
    if not text:
        return ""
    lowered = text.lower()
    no_punct = _PUNCT_RE.sub(" ", lowered)
    collapsed = _WS_RE.sub(" ", no_punct)
    return collapsed.strip()


def record_niche_failure(
    db,
    product_type: str,
    niche_key: str,
    failure_reason: str,
    failure_score=None,
) -> bool:
    """Insert one niche_failures row, idempotently.

    Returns True if a new row was inserted, False if it already existed (the
    unique constraint on (product_type, niche_key, failure_reason) fired and the
    duplicate was rolled back and skipped). Never raises on a duplicate.
    """
    record = NicheFailure(
        product_type=product_type,
        niche_key=niche_key,
        failure_reason=failure_reason,
        failure_score=failure_score,
    )
    db.add(record)
    try:
        db.flush()
        return True
    except IntegrityError:
        db.rollback()
        print(
            f"[NicheFailureHistory] Duplicate failure row skipped "
            f"(product_type={product_type!r}, niche_key={niche_key!r}, "
            f"reason={failure_reason!r})"
        )
        return False


def get_blocked_niche_keys(
    db,
    product_type: str,
    niche_keys,
    cooldown_days: int,
) -> dict:
    """Return niche_failures within the cooldown window for the given keys.

    Queries niche_failures for rows where product_type matches, niche_key is in
    `niche_keys`, and created_at >= now - cooldown_days. Returns a dict mapping
    niche_key → the most recent blocking NicheFailure row, so callers can log the
    failure_reason and how many days remain in the cooldown.
    """
    keys = list({k for k in niche_keys if k})
    if not keys:
        return {}

    cutoff = datetime.now(timezone.utc) - timedelta(days=cooldown_days)

    rows = (
        db.query(NicheFailure)
        .filter(
            NicheFailure.product_type == product_type,
            NicheFailure.niche_key.in_(keys),
            NicheFailure.created_at >= cutoff,
        )
        .order_by(NicheFailure.created_at.desc())
        .all()
    )

    blocked: dict = {}
    for row in rows:
        # Rows are newest-first; keep the first (most recent) per niche_key.
        blocked.setdefault(row.niche_key, row)
    return blocked


def cooldown_days_remaining(failure_row, cooldown_days: int):
    """Whole days left in the cooldown for a NicheFailure row (>= 0), or None.

    Returns None if the row's created_at is missing (can't compute).
    """
    created = getattr(failure_row, "created_at", None)
    if created is None:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    expires = created + timedelta(days=cooldown_days)
    remaining = expires - datetime.now(timezone.utc)
    return max(0, remaining.days)
