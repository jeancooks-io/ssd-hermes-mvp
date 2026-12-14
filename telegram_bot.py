import os
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)
from event_utils import mark_latest_event_done
import json
from db import SessionLocal
from models import Task, Approval


from bus import publish_event
from approval_utils import approve_task, reject_task, get_latest_decision, get_recent_decisions
from hermes_actions import act_on_niche, act_on_design
from task_utils import get_all_tasks, update_task_status, get_task, get_recent_tasks, get_active_tasks
from listing_utils import get_latest_listing_draft_for_task

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN or not os.getenv("AUTHORIZED_CHAT_ID"):
    raise SystemExit("TELEGRAM_BOT_TOKEN and AUTHORIZED_CHAT_ID must be set in .env (see .env.example)")
AUTHORIZED_CHAT_ID = int(os.getenv("AUTHORIZED_CHAT_ID"))

HELP_TEXT = (
    "Hermes approval bot commands:\n"
    "/start - welcome\n"
    "/help - this message\n"
    "/status - active tasks\n"
    "/task <task_id> - show task info\n"
    "/approvals - list pending approvals (alias: /pending)\n"
    "/recent - recent Telegram decisions\n"
    "/approve_niche <task_id>\n"
    "/reject_niche <task_id>\n"
    "/skip_niche <task_id>\n"
    "/approve_design <task_id>\n"
    "/reject_design <task_id> <reason>\n"
    "/revise_design <task_id> <reason>\n"
    "/pipeline <product_type> <query> - start a pipeline"
)


def _authorized(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and chat.id == AUTHORIZED_CHAT_ID


def _parse_task_id(args):
    if not args:
        return None
    try:
        return int(args[0])
    except (ValueError, TypeError):
        return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(
        "Hermes approval bot is online. Send /help for commands."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    await update.message.reply_text(HELP_TEXT)


async def task_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /task <task_id>")
        return
    task = get_task(task_id)
    if not task:
        await update.message.reply_text(f"Task {task_id} not found.")
        return
    try:
        payload = json.loads(task.payload) if task.payload else {}
    except Exception:
        payload = {}
    niche_decision = get_latest_decision(task_id, "niche") or "none"
    design_decision = get_latest_decision(task_id, "design") or "none"
    await update.message.reply_text(
        f"Task {task.id} | {task.status}\n"
        f"Product: {payload.get('product_type', '-')}\n"
        f"Query: {payload.get('query', '-')}\n"
        f"Niche decision: {niche_decision}\n"
        f"Design decision: {design_decision}"
    )


async def recent_decisions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    rows = get_recent_decisions(10)
    if not rows:
        await update.message.reply_text("No decisions recorded yet.")
        return
    lines = [
        f"Task {r.task_id} | {r.entity_type} | {r.decision} | {r.decided_at}"
        for r in rows
    ]
    await update.message.reply_text("\n".join(lines))


async def approve_niche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /approve_niche <task_id>")
        return
    await update.message.reply_text(act_on_niche(task_id, "approved"))


async def reject_niche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /reject_niche <task_id>")
        return
    await update.message.reply_text(act_on_niche(task_id, "rejected"))


async def skip_niche(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /skip_niche <task_id>")
        return
    await update.message.reply_text(act_on_niche(task_id, "skipped"))


async def revise_design(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /revise_design <task_id> <reason>")
        return
    reason = " ".join(context.args[1:])
    await update.message.reply_text(act_on_design(task_id, "revision", reason=reason))


_CALLBACK_ACTIONS = {
    "approve_niche": ("niche", "approved"),
    "reject_niche": ("niche", "rejected"),
    "skip_niche": ("niche", "skipped"),
    "approve_design": ("design", "approved"),
    "reject_design": ("design", "rejected"),
    "revise_design": ("design", "revision"),
}


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None:
        return
    if not _authorized(update):
        await query.answer()
        return
    await query.answer()

    data = query.data or ""
    try:
        action, raw_task_id = data.split(":", 1)
        task_id = int(raw_task_id)
    except (ValueError, TypeError):
        await query.message.reply_text(f"Unrecognized action: {data}")
        return

    mapping = _CALLBACK_ACTIONS.get(action)
    if not mapping:
        await query.message.reply_text(f"Unrecognized action: {data}")
        return

    entity, decision = mapping
    if entity == "niche":
        result = act_on_niche(task_id, decision)
    else:
        result = act_on_design(task_id, decision)

    # Remove the buttons so duplicate clicks are avoided at the UI layer too.
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await query.message.reply_text(result)
    if entity == "design" and decision in ("rejected", "revision"):
        await query.message.reply_text(
            f"Tip: send /{action} {task_id} <reason> next time so the design agent knows what to change."
        )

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

async def approve_design(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /approve_design <task_id>")
        return
    await update.message.reply_text(act_on_design(task_id, "approved"))


async def reject_design(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _authorized(update):
        return
    task_id = _parse_task_id(context.args)
    if task_id is None:
        await update.message.reply_text("Usage: /reject_design <task_id> <reason>")
        return
    reason = " ".join(context.args[1:])
    await update.message.reply_text(act_on_design(task_id, "rejected", reason=reason))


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
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("pipeline", pipeline))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("task", task_info))
    app.add_handler(CommandHandler("recent", recent_decisions))
    app.add_handler(CommandHandler("approve_niche", approve_niche))
    app.add_handler(CommandHandler("reject_niche", reject_niche))
    app.add_handler(CommandHandler("skip_niche", skip_niche))
    app.add_handler(CommandHandler("approve_design", approve_design))
    app.add_handler(CommandHandler("reject_design", reject_design))
    app.add_handler(CommandHandler("revise_design", revise_design))
    app.add_handler(CommandHandler("approvals", pending_approvals))
    app.add_handler(CommandHandler("pending", pending_approvals))
    app.add_handler(CommandHandler("pending_approvals", pending_approvals))
    app.add_handler(CommandHandler("review_listing", review_listing))
    app.add_handler(CommandHandler("approve_listing", approve_listing))
    app.add_handler(CommandHandler("reject_listing", reject_listing))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.run_polling()

if __name__ == "__main__":
    main()
