import os
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes
from event_utils import mark_latest_event_done
import json
from db import SessionLocal
from models import Task, Approval


from bus import publish_event
from approval_utils import approve_task, reject_task
from task_utils import get_all_tasks, update_task_status, get_task, get_recent_tasks, get_active_tasks
from listing_utils import get_latest_listing_draft_for_task

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
AUTHORIZED_CHAT_ID = int(os.getenv("AUTHORIZED_CHAT_ID"))

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return
    await update.message.reply_text("ShiftStudio bot is online.")

async def pipeline(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if len(context.args) < 2:
        await update.message.reply_text("Usage: /pipeline <product_type> <research query>")
        return

    product_type = context.args[0]
    query = " ".join(context.args[1:])

    db = SessionLocal()

    task_payload = {
        "product_type": product_type,
        "query": query
    }

    task = Task(
        task_type="product_pipeline",
        status="pending",
        payload=json.dumps(task_payload)
    )

    db.add(task)
    db.commit()
    db.refresh(task)
    db.close()

    publish_event(
        event_type="pipeline.start",
        source_agent="telegram",
        payload=task_payload,
        task_id=task.id
    )

    await update.message.reply_text(
        f"Started pipeline for: {product_type} | {query}\nTask ID: {task.id}"
    )

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    tasks = get_active_tasks(10)

    if not tasks:
        await update.message.reply_text("No active tasks found.")
        return

    lines = []
    for task in tasks:
        try:
            payload = json.loads(task.payload) if task.payload else {}
        except Exception:
            payload = {}

        product_type = payload.get("product_type", "-")
        query = payload.get("query", "-")

        lines.append(
            f"Task {task.id} | {task.status}\n"
            f"Product: {product_type}\n"
            f"Query: {query}"
        )

    await update.message.reply_text("\n\n".join(lines))

async def pending_approvals(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    db = SessionLocal()
    approvals = (
        db.query(Approval)
        .filter(Approval.status == "pending")
        .order_by(Approval.id.desc())
        .all()
    )
    db.close()

    if not approvals:
        await update.message.reply_text("No pending approvals.")
        return

    lines = []
    for approval in approvals:
        task = get_task(approval.task_id)
        if task:
            try:
                payload = json.loads(task.payload) if task.payload else {}
            except Exception:
                payload = {}
        else:
            payload = {}

        product_type = payload.get("product_type", "-")
        query = payload.get("query", "-")

        lines.append(
            f"Approval {approval.id} | Task {approval.task_id} | {approval.approval_type}\n"
            f"Status: {approval.status}\n"
            f"Product: {product_type}\n"
            f"Query: {query}"
        )

    await update.message.reply_text("\n\n".join(lines))

async def approve(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /approve <task_id>")
        return

    task_id = int(context.args[0])

    approved = approve_task(task_id)

    if not approved:
        await update.message.reply_text(f"No pending approval found for task {task_id}")
        return

    mark_latest_event_done(task_id, "etsy.draft_ready")

    publish_event(
        event_type="etsy.publish_approved",
        source_agent="telegram",
        payload={"task_id": task_id},
        task_id=task_id
    )

    await update.message.reply_text(f"Approved task {task_id}")

async def publish(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /publish <task_id>")
        return

    task_id = int(context.args[0])
    task = get_task(task_id)

    if not task:
        await update.message.reply_text(f"Task {task_id} not found")
        return

    if task.status != "ready_to_publish":
        await update.message.reply_text(
            f"Task {task_id} is not ready to publish. Current status: {task.status}"
        )
        return

    publish_event(
        event_type="etsy.publish_requested",
        source_agent="telegram",
        payload={"task_id": task_id},
        task_id=task_id
    )

    await update.message.reply_text(f"Publish requested for task {task_id}")

async def approve_design(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /approve_design <task_id>")
        return

    task_id = int(context.args[0])

    approved = approve_task(task_id, "design")

    if not approved:
        await update.message.reply_text(f"No pending design approval found for task {task_id}")
        return

    task = get_task(task_id)
    try:
        task_payload = json.loads(task.payload) if task and task.payload else {}
    except Exception:
        task_payload = {}

    product_type = task_payload.get("product_type")
    if not product_type:
        await update.message.reply_text(
            f"Cannot approve design for task {task_id}: task payload is missing product_type."
        )
        return

    publish_event(
        event_type="design.approved",
        source_agent="telegram",
        payload={"task_id": task_id, "approval_type": "design", "product_type": product_type},
        task_id=task_id
    )

    await update.message.reply_text(f"Approved design for task {task_id}")


async def reject_design(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /reject_design <task_id>")
        return

    task_id = int(context.args[0])

    rejected = reject_task(task_id, "design")

    if not rejected:
        await update.message.reply_text(f"No pending design approval found for task {task_id}")
        return

    publish_event(
        event_type="design.rejected",
        source_agent="telegram",
        payload={"task_id": task_id, "approval_type": "design"},
        task_id=task_id
    )

    await update.message.reply_text(f"Rejected design for task {task_id}")


async def review_listing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /review_listing <task_id>")
        return

    task_id = int(context.args[0])
    db = SessionLocal()
    try:
        draft = get_latest_listing_draft_for_task(db, task_id)
        if not draft:
            await update.message.reply_text(f"No listing draft found for task {task_id}.")
            return

        # Fetch current listing_draft approval status
        from models import Approval
        approval = (
            db.query(Approval)
            .filter(
                Approval.task_id == task_id,
                Approval.approval_type == "listing_draft",
            )
            .order_by(Approval.id.desc())
            .first()
        )
        approval_status = approval.status if approval else "none"

        try:
            tags = json.loads(draft.tags_json) if draft.tags_json else []
            tags_display = ", ".join(tags)
        except Exception:
            tags_display = draft.tags_json or ""

        lines = [
            f"Draft #{draft.id} | Task {task_id}",
            f"Product:     {draft.product_type}",
            f"Title:       {draft.title}",
            f"Price:       ${draft.price:.2f}",
            f"Tags:        {tags_display}",
            f"Description: {draft.description}",
            f"Mockup:      {draft.mockup_notes or '-'}",
            f"Approval:    {approval_status}",
        ]
        await update.message.reply_text("\n".join(lines))
    finally:
        db.close()


async def approve_listing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /approve_listing <task_id>")
        return

    task_id = int(context.args[0])

    approved = approve_task(task_id, "listing_draft")
    if not approved:
        await update.message.reply_text(
            f"No pending listing_draft approval found for task {task_id}."
        )
        return

    task = get_task(task_id)
    try:
        task_payload = json.loads(task.payload) if task and task.payload else {}
    except Exception:
        task_payload = {}

    product_type = task_payload.get("product_type", "")

    mark_latest_event_done(task_id, "listing.draft.created")

    publish_event(
        event_type="listing.approved",
        source_agent="telegram",
        payload={
            "task_id": task_id,
            "approval_type": "listing_draft",
            "product_type": product_type,
        },
        task_id=task_id,
    )

    await update.message.reply_text(
        f"Listing draft approved for task {task_id}. Status will advance to listing_approved."
    )


async def reject_listing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id != AUTHORIZED_CHAT_ID:
        return

    if not context.args:
        await update.message.reply_text("Usage: /reject_listing <task_id>")
        return

    task_id = int(context.args[0])

    rejected = reject_task(task_id, "listing_draft")
    if not rejected:
        await update.message.reply_text(
            f"No pending listing_draft approval found for task {task_id}."
        )
        return

    task = get_task(task_id)
    try:
        task_payload = json.loads(task.payload) if task and task.payload else {}
    except Exception:
        task_payload = {}

    product_type = task_payload.get("product_type", "")

    publish_event(
        event_type="listing.rejected",
        source_agent="telegram",
        payload={
            "task_id": task_id,
            "approval_type": "listing_draft",
            "product_type": product_type,
        },
        task_id=task_id,
    )

    await update.message.reply_text(
        f"Listing draft rejected for task {task_id}. A new draft will be generated automatically."
    )


def main():
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("pipeline", pipeline))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("approve", approve))
    app.add_handler(CommandHandler("publish", publish))
    app.add_handler(CommandHandler("approve_design", approve_design))
    app.add_handler(CommandHandler("reject_design", reject_design))
    app.add_handler(CommandHandler("pending_approvals", pending_approvals))
    app.add_handler(CommandHandler("review_listing", review_listing))
    app.add_handler(CommandHandler("approve_listing", approve_listing))
    app.add_handler(CommandHandler("reject_listing", reject_listing))

    app.run_polling()

if __name__ == "__main__":
    main()
