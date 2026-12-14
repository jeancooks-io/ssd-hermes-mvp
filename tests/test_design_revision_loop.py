"""tests/test_design_revision_loop.py
====================================
Human-in-the-loop design review: a rejected design goes back to the design
agent with the reviewer's reason, until DESIGN_MAX_ATTEMPTS is reached.

The design agent itself is mocked; no external calls are made.
"""

import json
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("OPENROUTER_API_KEY", "test-key-placeholder")

import pytest

import orchestrator
from approval_utils import create_approval
from bus import publish_event
from db import SessionLocal, engine
from hermes_actions import act_on_design
from models import Base, Event, Task

RESEARCH = {
    "product_type": "t-shirt",
    "query": "retro cat",
    "audience": "cat lovers",
    "top_keywords": ["retro cat"],
    "design_options": [],
    "recommended_option": {},
}


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


def _task_awaiting_design_review():
    db = SessionLocal()
    try:
        task = Task(task_type="product_pipeline", status="awaiting_design_approval",
                    payload=json.dumps({"product_type": "t-shirt"}))
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id
    finally:
        db.close()
    publish_event("demand.validated", "demand_agent", {"research_payload": RESEARCH}, task_id)
    publish_event("design.completed", "design_agent",
                  {"selected_concept": "Cat in sunglasses", "design_prompt": "a cat, sunglasses"}, task_id)
    _mark_all_done()
    create_approval(task_id, "design")
    return task_id


def _mark_all_done():
    db = SessionLocal()
    try:
        db.query(Event).update({Event.status: "done"})
        db.commit()
    finally:
        db.close()


def _status(task_id):
    db = SessionLocal()
    try:
        return db.query(Task).filter(Task.id == task_id).one().status
    finally:
        db.close()


def _rejection_payloads(task_id):
    db = SessionLocal()
    try:
        rows = db.query(Event).filter(Event.task_id == task_id,
                                      Event.event_type == "design.rejected").all()
        return [json.loads(r.payload) for r in rows]
    finally:
        db.close()


def test_rejection_reason_is_logged():
    task_id = _task_awaiting_design_review()
    msg = act_on_design(task_id, "rejected", reason="Too busy, simplify it")
    assert "Too busy, simplify it" in msg and "sent back to the design agent" in msg
    assert _rejection_payloads(task_id) == [{
        "task_id": task_id, "approval_type": "design",
        "decision": "rejected", "reason": "Too busy, simplify it",
    }]


def test_rejection_without_reason_is_still_logged():
    task_id = _task_awaiting_design_review()
    act_on_design(task_id, "rejected")
    assert _rejection_payloads(task_id)[0]["reason"] == "No reason given"


def test_rejected_design_goes_back_to_design_agent_with_feedback():
    task_id = _task_awaiting_design_review()
    act_on_design(task_id, "revision", reason="Use bolder colors")

    with patch.object(orchestrator, "handle_design") as design:
        orchestrator.process_pending_events()

    design.assert_called_once()
    sent = json.loads(design.call_args.args[0].payload)
    assert sent["query"] == "retro cat"
    assert sent["revision_feedback"] == {
        "attempt": 2,
        "reason": "Use bolder colors",
        "previous_concept": "Cat in sunglasses",
        "previous_prompt": "a cat, sunglasses",
    }
    assert _status(task_id) == "running_design"


def test_new_design_version_gets_its_own_review():
    task_id = _task_awaiting_design_review()
    act_on_design(task_id, "rejected", reason="Not funny enough")
    with patch.object(orchestrator, "handle_design"):
        orchestrator.process_pending_events()

    # The redesigned brief arrives and waits for review again.
    publish_event("design.completed", "design_agent", {"selected_concept": "v2"}, task_id)
    with patch.object(orchestrator.telegram_notifier, "notify_design_completed"):
        orchestrator.process_pending_events()
    assert _status(task_id) == "awaiting_design_approval"

    # A second click on the old rejection is ignored; the new version can be approved.
    with patch("hermes_actions.publish_event") as pub:
        assert "Design Approved" in act_on_design(task_id, "approved")
    assert pub.call_args.kwargs["event_type"] == "design.approved"


def test_repeat_click_without_pending_review_does_nothing():
    task_id = _task_awaiting_design_review()
    act_on_design(task_id, "rejected", reason="x")
    assert "already rejected" in act_on_design(task_id, "rejected", reason="x")
    assert len(_rejection_payloads(task_id)) == 1


def test_run_stops_after_max_design_attempts():
    task_id = _task_awaiting_design_review()
    with patch.object(orchestrator, "DESIGN_MAX_ATTEMPTS", 2), \
         patch.object(orchestrator, "handle_design") as design, \
         patch.object(orchestrator.telegram_notifier, "notify_design_completed"):
        act_on_design(task_id, "rejected", reason="first")
        orchestrator.process_pending_events()
        assert design.call_count == 1

        publish_event("design.completed", "design_agent", {"selected_concept": "v2"}, task_id)
        orchestrator.process_pending_events()
        act_on_design(task_id, "rejected", reason="second")
        orchestrator.process_pending_events()

    assert design.call_count == 1
    assert _status(task_id) == "design_rejected"
