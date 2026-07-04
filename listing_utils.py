from models import ListingDraft


def create_listing_draft(db, task_id, asset_id, product_type, title, tags_json, description, price, mockup_notes=None):
    draft = ListingDraft(
        task_id=task_id,
        asset_id=asset_id,
        product_type=product_type,
        title=title,
        tags_json=tags_json,
        description=description,
        price=price,
        mockup_notes=mockup_notes,
        status="draft",
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def get_listing_draft(db, draft_id):
    return db.query(ListingDraft).filter(ListingDraft.id == draft_id).first()


def get_listing_drafts_for_task(db, task_id):
    return (
        db.query(ListingDraft)
        .filter(ListingDraft.task_id == task_id)
        .order_by(ListingDraft.id.asc())
        .all()
    )


def get_latest_listing_draft_for_task(db, task_id):
    """Return the most recently created ListingDraft for a task, or None."""
    return (
        db.query(ListingDraft)
        .filter(ListingDraft.task_id == task_id)
        .order_by(ListingDraft.id.desc())
        .first()
    )
