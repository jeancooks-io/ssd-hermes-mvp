from db import SessionLocal
from models import Event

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
