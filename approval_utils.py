from datetime import datetime, timezone

from db import SessionLocal
from models import Approval, TelegramApproval


def _iso_now():
    return datetime.now(timezone.utc).isoformat()


def record_approval(task_id, entity_type, decision, decided_at=None):
    """Append an auditable Telegram decision row. Returns the new row id."""
    db = SessionLocal()
    try:
        row = TelegramApproval(
            task_id=task_id,
            entity_type=entity_type,
            decision=decision,
            decided_at=decided_at or _iso_now(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def get_latest_decision(task_id, entity_type):
    """Return the most recent recorded decision string for (task, entity), or None."""
    db = SessionLocal()
    try:
        row = (
            db.query(TelegramApproval)
            .filter(
                TelegramApproval.task_id == task_id,
                TelegramApproval.entity_type == entity_type,
            )
            .order_by(TelegramApproval.id.desc())
            .first()
        )
        return row.decision if row else None
    finally:
        db.close()


def get_recent_decisions(limit=10):
    db = SessionLocal()
    try:
        return (
            db.query(TelegramApproval)
            .order_by(TelegramApproval.id.desc())
            .limit(limit)
            .all()
        )
    finally:
        db.close()


def create_approval(task_id, approval_type):
    if task_id is None:
        print(
            f"[approval_utils] WARNING: create_approval called with task_id=None "
            f"(approval_type={approval_type}). Skipping — no approval row created for null task."
        )
        return None

    db = SessionLocal()

    approval = Approval(
        task_id=task_id,
        approval_type=approval_type,
        status="pending"
    )

    db.add(approval)
    db.commit()
    db.refresh(approval)
    db.close()
    return approval.id


def approve_task(task_id, approval_type="design"):
    db = SessionLocal()

    approval = (
        db.query(Approval)
        .filter(
            Approval.task_id == task_id,
            Approval.approval_type == approval_type,
            Approval.status == "pending"
        )
        .order_by(Approval.id.desc())
        .first()
    )

    if not approval:
        db.close()
        return False

    approval.status = "approved"
    db.commit()
    db.close()
    return True


def reject_task(task_id, approval_type="design"):
    db = SessionLocal()

    approval = (
        db.query(Approval)
        .filter(
            Approval.task_id == task_id,
            Approval.approval_type == approval_type,
            Approval.status == "pending"
        )
        .order_by(Approval.id.desc())
        .first()
    )

    if not approval:
        db.close()
        return False

    approval.status = "rejected"
    db.commit()
    db.close()
    return True

def has_pending_approval(task_id, approval_type="design"):
    """True if the task has an approval of this type still waiting for a decision."""
    db = SessionLocal()
    try:
        return (
            db.query(Approval)
            .filter(
                Approval.task_id == task_id,
                Approval.approval_type == approval_type,
                Approval.status == "pending",
            )
            .first()
            is not None
        )
    finally:
        db.close()
