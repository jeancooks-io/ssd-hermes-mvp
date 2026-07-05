from db import SessionLocal
from models import Approval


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