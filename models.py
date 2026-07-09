from sqlalchemy import Column, Integer, String, Text, DateTime, ForeignKey, Float, UniqueConstraint
from sqlalchemy.sql import func
from db import Base

class Task(Base):
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True)
    task_type = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

class Event(Base):
    __tablename__ = "events"

    id = Column(Integer, primary_key=True)
    event_type = Column(String, nullable=False)
    source_agent = Column(String, nullable=False)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    payload = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="pending")
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Approval(Base):
    __tablename__ = "approvals"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False)
    approval_type = Column(String, nullable=False)
    status = Column(String, nullable=False, default="pending")
    requested_at = Column(DateTime(timezone=True), server_default=func.now())

class TelegramApproval(Base):
    # Audit log of decisions made through the Telegram approval surface.
    # Niche decisions have no other home; design decisions are also mirrored
    # here for a single, idempotent record of every Telegram action.
    __tablename__ = "telegram_approvals"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=False)
    entity_type = Column(String, nullable=False)   # "niche" | "design"
    decision = Column(String, nullable=False)       # approved|rejected|skipped|revision
    decided_at = Column(String, nullable=False)      # ISO timestamp string


class NicheFailure(Base):
    """History of niches that previously failed niche discovery.

    Written when niche discovery rejects candidates (e.g. no candidate cleared
    any threshold tier). Read back on later runs to skip re-researching the same
    niche within NICHE_FAILURE_COOLDOWN_DAYS.

    niche_key is the canonical, normalized form of the candidate text (see
    niche_utils.normalize_niche_key) so near-duplicates that differ only in
    case/punctuation/spacing collapse to the same key.

    The unique constraint keeps history idempotent: the same
    (product_type, niche_key, failure_reason) is recorded once. Duplicate
    inserts raise IntegrityError, which the write path catches and skips.
    """
    __tablename__ = "niche_failures"
    __table_args__ = (
        UniqueConstraint(
            "product_type", "niche_key", "failure_reason",
            name="uq_niche_failures_type_key_reason",
        ),
    )

    id = Column(Integer, primary_key=True)
    product_type = Column(String, nullable=False)
    niche_key = Column(String, nullable=False)
    failure_reason = Column(String, nullable=False)
    failure_score = Column(Float, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Setting(Base):
    __tablename__ = "settings"

    id = Column(Integer, primary_key=True)
    key = Column(String, unique=True, nullable=False)
    value = Column(Text, nullable=True)

class Asset(Base):
    # ORM registration only, so init_db.py provisions this table.
    # Columns mirror asset_repository.py's existing raw sqlite3 INSERT
    # exactly (column names, order, and value types) so that write path
    # continues to work unmodified against this schema.
    __tablename__ = "assets"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    storage_provider = Column(String, nullable=True)
    image_path = Column(String, nullable=True)
    metadata_path = Column(String, nullable=True)
    mime_type = Column(String, nullable=True)
    size_bytes = Column(Integer, nullable=True)
    prompt = Column(Text, nullable=True)
    negative_prompt = Column(Text, nullable=True)
    model = Column(String, nullable=True)
    metadata_json = Column(Text, nullable=True)
    # Stored as a string because asset_repository.py supplies its own
    # ISO-formatted timestamp string (from asset_storage.py) rather than
    # relying on a DB-side default.
    created_at = Column(String, nullable=True)

class ListingDraft(Base):
    __tablename__ = "listing_drafts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    asset_id = Column(Integer, nullable=True)
    product_type = Column(String, nullable=False)
    title = Column(Text, nullable=True)
    tags_json = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    price = Column(Float, nullable=True)
    mockup_notes = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="draft")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ── Demand-Validation tables ─────────────────────────────────────────────────

class DemandSignal(Base):
    """One scored validation record per demand-validation run.

    Columns
    -------
    task_id             FK to tasks (nullable for standalone signal captures)
    keyword             Primary search phrase evaluated
    product_type        Product type from research output
    niche               Niche / audience / angle
    marketplace         Source marketplace or data origin label
    opportunity_score   0-100 computed opportunity score
    competition_score   0-100 computed competition score (lower = less competitive)
    confidence_score    0-100 signal confidence (data quality indicator)
    outcome             Validation decision:
                          approved_for_design | rejected_low_demand |
                          rejected_high_competition | rejected_weak_signal |
                          rejected_insufficient_confidence
    rationale           Free-text explanation of decision (inspectable, auditable)
    risk_flags_json     JSON list of risk flag strings (e.g. ["high_competition"])
    raw_metadata_json   Full raw LLM/signal payload for auditability
    captured_at         ISO timestamp of this observation
    """
    __tablename__ = "demand_signals"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    keyword = Column(String, nullable=False)
    product_type = Column(String, nullable=False)
    niche = Column(String, nullable=True)
    marketplace = Column(String, nullable=True, default="etsy")
    opportunity_score = Column(Float, nullable=True)
    competition_score = Column(Float, nullable=True)
    confidence_score = Column(Float, nullable=True)
    outcome = Column(String, nullable=False)
    rationale = Column(Text, nullable=True)
    risk_flags_json = Column(Text, nullable=True)   # JSON list
    raw_metadata_json = Column(Text, nullable=True)  # full snapshot for audit
    captured_at = Column(String, nullable=False)     # ISO string


class DemandRankSnapshot(Base):
    """Time-series rank / signal observations for a keyword+product_type+niche key.

    Each run appends a new row so Hermes can compare across time and detect
    trend direction (rising / stable / declining / insufficient_history).

    rank_proxy          Best available rank signal (lower is better).
                        Label in rank_proxy_label explains what this number is
                        (e.g. "estimated_search_volume_score", "llm_demand_score").
    rank_proxy_label    Human-readable label for rank_proxy so trend analysis
                        is self-documenting.
    bestseller_flag     1 if a bestseller / strong-seller indicator was present.
    price               Observed price if available.
    review_count        Observed review count if available.
    rating              Observed rating if available.
    demand_signal_id    FK back to the demand_signals row for this run.
    captured_at         ISO timestamp (same value as parent demand_signals row).
    """
    __tablename__ = "demand_rank_snapshots"

    id = Column(Integer, primary_key=True)
    keyword = Column(String, nullable=False)
    product_type = Column(String, nullable=False)
    niche = Column(String, nullable=True)
    marketplace = Column(String, nullable=True, default="etsy")
    rank_proxy = Column(Float, nullable=True)
    rank_proxy_label = Column(String, nullable=True)
    bestseller_flag = Column(Integer, nullable=True, default=0)  # 0/1
    price = Column(Float, nullable=True)
    review_count = Column(Integer, nullable=True)
    rating = Column(Float, nullable=True)
    demand_signal_id = Column(Integer, ForeignKey("demand_signals.id"), nullable=True)
    captured_at = Column(String, nullable=False)  # ISO string


class PrintifyProduct(Base):
    """
    Records Printify products created from approved Hermes listing drafts.
    One row per successful product creation call.
    """
    __tablename__ = "printify_products"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    listing_draft_id = Column(Integer, nullable=True)           # FK to listing_drafts.id
    asset_id = Column(Integer, nullable=True)                   # FK to assets.id
    printify_product_id = Column(String, nullable=False)        # Printify's product id string
    printify_shop_id = Column(String, nullable=False)
    blueprint_id = Column(Integer, nullable=True)
    print_provider_id = Column(Integer, nullable=True)
    printify_image_id = Column(String, nullable=True)           # Printify image library id
    title = Column(Text, nullable=True)
    status = Column(String, nullable=False, default="draft")    # draft | published | failed
    raw_response_json = Column(Text, nullable=True)             # full API response for audit
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class EtsyListing(Base):
    """
    Records Etsy listings created via Printify's publish endpoint.
    One row per successful publish call.

    Note: the Etsy listing_id is not returned directly by Printify's publish
    endpoint (Printify returns a success status, not the Etsy listing id).
    The etsy_listing_id column is populated if/when Etsy provides it.
    """
    __tablename__ = "etsy_listings"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    printify_product_id = Column(String, nullable=False)
    printify_shop_id = Column(String, nullable=False)
    listing_draft_id = Column(Integer, nullable=True)
    etsy_listing_id = Column(String, nullable=True)     # populated after Etsy confirms
    status = Column(String, nullable=False, default="publish_requested")
    # publish_requested | published | failed
    publish_response_json = Column(Text, nullable=True)  # full Printify publish response
    title = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class PrintifyOrder(Base):
    """
    Records Printify fulfillment orders created from an Etsy paid-order (sale)
    event. One row per Etsy receipt.

    This is the order/fulfillment-state table for the post-sale stage:
        Etsy listing -> Etsy sale -> Printify order fulfillment

    Idempotency
    -----------
    etsy_receipt_id is UNIQUE. A duplicate order-paid event for the same Etsy
    receipt cannot create a second Printify order — the intake path checks for
    an existing row keyed on this receipt id before doing any work, and the DB
    constraint is the backstop.

    origin
    ------
    'live'        — created from a real Etsy webhook / order-paid event.
    'seeded_test' — created by the synthetic seed path (seed_etsy_sale.py).
                    Seeded rows are unmistakably marked so a seeded order can
                    never be confused with a real buyer order.
    """
    __tablename__ = "printify_orders"
    __table_args__ = (
        UniqueConstraint("etsy_receipt_id", name="uq_printify_orders_receipt"),
    )

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), nullable=True)
    etsy_receipt_id = Column(String, nullable=False)            # idempotency key (unique)
    etsy_listing_id = Column(String, nullable=True)             # Etsy listing id from the sale line item
    printify_product_id = Column(String, nullable=True)         # mapped Printify product id
    printify_shop_id = Column(String, nullable=True)
    printify_order_id = Column(String, nullable=True)           # Printify's order id after creation
    quantity = Column(Integer, nullable=True, default=1)
    origin = Column(String, nullable=False, default="live")     # live | seeded_test
    status = Column(String, nullable=False, default="received")
    # received | submitted | failed
    line_items_json = Column(Text, nullable=True)               # resolved Printify line items
    raw_receipt_json = Column(Text, nullable=True)              # full inbound Etsy receipt payload
    raw_response_json = Column(Text, nullable=True)             # full Printify order response
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
