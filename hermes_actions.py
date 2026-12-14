"""Shared decision logic for the Hermes Telegram approval surface.

Both slash commands and inline-button callbacks route through these functions so
they map to identical underlying behavior. Each returns a plain-text confirmation
string to send back to the operator.

Decisions are recorded in the `telegram_approvals` audit table (idempotency
source of truth). Design decisions additionally drive the existing pipeline via
the `approvals` table + `design.approved` / `design.rejected` events, exactly as
the pre-existing `/approve_design` command did. Niche has no pipeline gate today
(the orchestrator auto-proceeds on `niche.selected`), so a niche decision is
recorded and confirmed but does not alter routing.
"""

import json

from approval_utils import (
    approve_task,
    reject_task,
    record_approval,
    get_latest_decision,
    has_pending_approval,
)
from bus import publish_event
from event_utils import get_latest_event_payload
from task_utils import get_task

VALID_NICHE = {"approved", "rejected", "skipped"}
VALID_DESIGN = {"approved", "rejected", "revision"}


def _niche_name(task_id):
    payload = get_latest_event_payload(task_id, "niche.selected")
    return (payload or {}).get("selected_niche") or "-"


def _product_type(task_id):
    task = get_task(task_id)
    if not task or not task.payload:
        return ""
    try:
        return (json.loads(task.payload) or {}).get("product_type", "")
    except Exception:
        return ""


def _log(task_id, entity_type, decision):
    from approval_utils import _iso_now
    print(
        f"[TelegramAction] task_id={task_id} entity={entity_type} "
        f"decision={decision} at={_iso_now()}"
    )


def act_on_niche(task_id, decision):
    """decision: approved | rejected | skipped. Returns confirmation text."""
    assert decision in VALID_NICHE
    task = get_task(task_id)
    if not task:
        return f"Task {task_id} not found."

    existing = get_latest_decision(task_id, "niche")
    if existing:
        return f"Niche for task {task_id} already {existing}. No action taken."

    record_approval(task_id, "niche", decision)
    _log(task_id, "niche", decision)
    niche = _niche_name(task_id)

    if decision == "approved":
        return (
            f"Niche Approved\n\nTask: {task_id}\nNiche: {niche}\n"
            "Next step: Hermes will continue into design generation."
        )
    if decision == "rejected":
        return (
            f"Niche Rejected\n\nTask: {task_id}\nNiche: {niche}\n"
            "Status: workflow stopped."
        )
    return (
        f"Niche Skipped\n\nTask: {task_id}\nNiche: {niche}\n"
        "Status: skipped by operator."
    )


def act_on_design(task_id, decision, reason=None):
    """decision: approved | rejected | revision. Returns confirmation text.

    A rejected design goes back to the design agent with the reviewer's
    reason, so each new version gets its own approval round. Decisions only
    apply while a design is waiting for review, which keeps repeat clicks
    harmless.
    """
    assert decision in VALID_DESIGN
    task = get_task(task_id)
    if not task:
        return f"Task {task_id} not found."

    if not has_pending_approval(task_id, "design"):
        existing = get_latest_decision(task_id, "design")
        if existing:
            return f"Design for task {task_id} already {existing}. No action taken."
        return f"No pending design approval found for task {task_id}."

    niche = _niche_name(task_id)

    if decision == "approved":
        if not approve_task(task_id, "design"):
            return f"No pending design approval found for task {task_id}."
        product_type = _product_type(task_id)
        if not product_type:
            return (
                f"Cannot approve design for task {task_id}: "
                "task payload is missing product_type."
            )
        record_approval(task_id, "design", "approved")
        _log(task_id, "design", "approved")
        publish_event(
            event_type="design.approved",
            source_agent="telegram",
            payload={
                "task_id": task_id,
                "approval_type": "design",
                "product_type": product_type,
            },
            task_id=task_id,
        )
        return (
            f"Design Approved\n\nTask: {task_id}\nNiche: {niche}\n"
            "Status: ready for Printify."
        )

    # rejected or revision — the design goes back to the design agent with
    # the reviewer's reason. The reason is stored on the design.rejected
    # event, which is the audit record for this decision.
    reason = (reason or "").strip() or "No reason given"
    if not reject_task(task_id, "design"):
        return f"No pending design approval found for task {task_id}."
    record_approval(task_id, "design", decision)
    _log(task_id, "design", decision)
    publish_event(
        event_type="design.rejected",
        source_agent="telegram",
        payload={
            "task_id": task_id,
            "approval_type": "design",
            "decision": decision,
            "reason": reason,
        },
        task_id=task_id,
    )
    title = "Revision Requested" if decision == "revision" else "Design Rejected"
    return (
        f"{title}\n\nTask: {task_id}\nNiche: {niche}\nReason: {reason}\n"
        "Status: sent back to the design agent for a new version."
    )
