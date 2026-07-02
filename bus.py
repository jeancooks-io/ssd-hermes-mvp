import json
from db import SessionLocal
from models import Event

def publish_event(event_type, source_agent, payload, task_id=None):
    db = SessionLocal()
    event = Event(
        event_type=event_type,
        source_agent=source_agent,
        task_id=task_id,
        payload=json.dumps(payload),
        status="pending"
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    db.close()
    return event.id

def get_pending_events(event_type=None):
    db = SessionLocal()
    query = db.query(Event).filter(Event.status == "pending")
    if event_type:
        query = query.filter(Event.event_type == event_type)
    events = query.order_by(Event.id.asc()).all()
    db.close()
    return events

def mark_event_done(event_id):
    db = SessionLocal()
    event = db.query(Event).filter(Event.id == event_id).first()
    if event:
        event.status = "done"
        db.commit()
    db.close()
