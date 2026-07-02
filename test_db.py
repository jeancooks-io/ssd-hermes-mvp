from db import SessionLocal
from models import Task

db = SessionLocal()

task = Task(task_type="pipeline.start", status="pending", payload='{"product_type":"tshirt"}')
db.add(task)
db.commit()
db.refresh(task)

print(f"Created task ID: {task.id}")

tasks = db.query(Task).all()
for t in tasks:
    print(t.id, t.task_type, t.status, t.payload)

db.close()
