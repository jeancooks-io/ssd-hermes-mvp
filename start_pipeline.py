import json
from db import SessionLocal
from models import Task
from bus import publish_event

db = SessionLocal()

task = Task(
    task_type="product_pipeline",
    status="pending",
    payload=json.dumps({"product_type": "t-shirt"})   # no query — niche discovery fires
)

db.add(task)
db.commit()
db.refresh(task)

publish_event(
    event_type="pipeline.start",
    source_agent="user",
    payload={"product_type": "t-shirt"},   # no query — triggers auto niche discovery
    task_id=task.id
)

print(f"Started pipeline with task ID: {task.id}")

db.close()
