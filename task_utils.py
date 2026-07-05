from db import SessionLocal
from models import Task
import json


ACTIVE_STATUSES = (
    "pending",
    "running_research",
    "research_completed",
    "running_demand_validation",
    "demand_rejected",
    "running_design",
    "awaiting_design_approval",
    "running_asset_generation",
    "awaiting_publish_approval",
    "failed",
)


def update_task_status(task_id, new_status):
    if task_id is None:
        return

    db = SessionLocal()
    task = db.query(Task).filter(Task.id == task_id).first()

    if task:
        task.status = new_status
        db.commit()

    db.close()


def get_task(task_id):
    db = SessionLocal()
    task = db.query(Task).filter(Task.id == task_id).first()
    db.close()
    return task


def get_all_tasks():
    db = SessionLocal()
    tasks = db.query(Task).order_by(Task.id.asc()).all()
    db.close()
    return tasks


def get_recent_tasks(limit=10):
    db = SessionLocal()
    tasks = db.query(Task).order_by(Task.id.desc()).limit(limit).all()
    db.close()
    return tasks


def get_active_tasks(limit=10):
    db = SessionLocal()
    tasks = (
        db.query(Task)
        .filter(Task.status.in_(ACTIVE_STATUSES))
        .order_by(Task.id.desc())
        .limit(limit)
        .all()
    )
    db.close()
    return tasks