import json
from db import SessionLocal
from models import Event


def get_latest_event_payload(task_id, event_type):
    """Return the parsed payload of the most recent event of a type for a task, or {}."""
    db = SessionLocal()
    try:
        evt = (
            db.query(Event)
            .filter(Event.task_id == task_id, Event.event_type == event_type)
            .order_by(Event.id.desc())
            .first()
        )
        if not evt or not evt.payload:
            return {}
        return json.loads(evt.payload) if isinstance(evt.payload, str) else evt.payload
    finally:
        db.close()


def mark_latest_event_done(task_id, event_type):
    db = SessionLocal()

    event = (
        db.query(Event)
        .filter(Event.task_id == task_id, Event.event_type == event_type, Event.status == "pending")
        .order_by(Event.id.desc())
        .first()
    )

    if event:
        event.status = "done"
        db.commit()

    db.close()
