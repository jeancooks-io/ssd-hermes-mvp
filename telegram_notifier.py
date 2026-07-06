"""Outbound Telegram notifications for Hermes pipeline events.

Called from the orchestrator's existing event handlers. Uses `requests` (already a
dependency) against the Telegram Bot HTTP API so no JobQueue / new dependency is
needed. Sends no-op safely when TELEGRAM_BOT_TOKEN / AUTHORIZED_CHAT_ID are unset,
so the orchestrator and tests never crash on a missing bot config.

Messages use Markdown parse_mode because the required templates contain *bold*
markers. The inbound bot (telegram_bot.py) sends plain confirmations; only these
notification templates need Markdown.
"""

import os

import requests
from dotenv import load_dotenv

from event_utils import get_latest_event_payload

load_dotenv()

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("AUTHORIZED_CHAT_ID")
_API = f"https://api.telegram.org/bot{BOT_TOKEN}" if BOT_TOKEN else None


def _enabled():
    return bool(BOT_TOKEN and CHAT_ID)


def _keyboard(rows):
    return {
        "inline_keyboard": [
            [{"text": text, "callback_data": data} for text, data in row]
            for row in rows
        ]
    }


def _send_message(text, reply_markup=None, parse_mode="Markdown"):
    if not _enabled():
        print("[telegram_notifier] disabled (no token/chat id) — skipping send")
        return
    import json as _json

    data = {"chat_id": CHAT_ID, "text": text}
    if parse_mode:
        data["parse_mode"] = parse_mode
    if reply_markup:
        data["reply_markup"] = _json.dumps(reply_markup)
    try:
        requests.post(f"{_API}/sendMessage", data=data, timeout=15)
    except Exception as e:
        print(f"[telegram_notifier] sendMessage failed: {e}")


def _send_photo(photo_path, caption, reply_markup=None, parse_mode="Markdown"):
    if not _enabled():
        print("[telegram_notifier] disabled (no token/chat id) — skipping photo")
        return
    import json as _json

    data = {"chat_id": CHAT_ID, "caption": caption}
    if parse_mode:
        data["parse_mode"] = parse_mode
    if reply_markup:
        data["reply_markup"] = _json.dumps(reply_markup)
    try:
        with open(photo_path, "rb") as fh:
            requests.post(
                f"{_API}/sendPhoto", data=data, files={"photo": fh}, timeout=30
            )
    except Exception as e:
        print(f"[telegram_notifier] sendPhoto failed: {e}")


def _selected_rationale(payload):
    """Recover the selected candidate's rationale from the scored-candidate list."""
    selected_query = payload.get("selected_query")
    for c in payload.get("all_scored_candidates", []) or []:
        if c.get("query") == selected_query:
            return c.get("rationale") or c.get("angle") or "-"
    return payload.get("selected_angle") or "-"


def _top_candidates_summary(payload, limit=3):
    cands = payload.get("all_scored_candidates", []) or []
    ranked = sorted(
        cands, key=lambda c: c.get("opportunity_score", 0), reverse=True
    )[:limit]
    if not ranked:
        return "(none)"
    return "\n".join(
        f"- {c.get('niche_name', '-')} ({c.get('query', '-')}) "
        f"opp={c.get('opportunity_score', 0)}"
        for c in ranked
    )


def notify_niche_selected(payload):
    task_id = payload.get("task_id")
    text = (
        "*Hermes Niche Candidate*\n\n"
        f"Task: {task_id}\n"
        f"Product: {payload.get('product_type', '-')}\n"
        f"Niche: {payload.get('selected_niche', '-')}\n"
        f"Query: {payload.get('selected_query', '-')}\n\n"
        "*Scores*\n"
        f"- Opportunity: {payload.get('opportunity_score', '-')}\n"
        f"- Competition: {payload.get('competition_score', '-')}\n"
        f"- Confidence: {payload.get('confidence_score', '-')}\n"
        f"- Rank proxy: {payload.get('rank_proxy_value', '-')}\n\n"
        "*Threshold*\n"
        f"- Passed on attempt: {payload.get('selection_attempt', '-')}\n"
        f"- Threshold used: {payload.get('threshold_used', '-')}\n\n"
        "*Why Hermes chose it:*\n"
        f"{_selected_rationale(payload)}"
    )
    keyboard = _keyboard([
        [
            ("Approve niche", f"approve_niche:{task_id}"),
            ("Reject niche", f"reject_niche:{task_id}"),
            ("Skip", f"skip_niche:{task_id}"),
        ]
    ])
    _send_message(text, reply_markup=keyboard)


def notify_niche_rejected(payload):
    task_id = payload.get("task_id")
    text = (
        "*Hermes Niche Rejected*\n\n"
        f"Task: {task_id}\n"
        f"Product: {payload.get('product_type', '-')}\n"
        "Status: no_viable_niche_found\n\n"
        "Reason:\n"
        f"{payload.get('reason', '-')}\n\n"
        "Top candidates:\n"
        f"{_top_candidates_summary(payload)}"
    )
    _send_message(text)


def notify_design_completed(payload):
    task_id = payload.get("task_id")
    niche = payload.get("niche") or get_latest_event_payload(
        task_id, "niche.selected"
    ).get("selected_niche") or payload.get("query", "-")
    image_path = payload.get("image_path")

    title = payload.get("title") or payload.get("text_idea") or "-"
    concept = payload.get("concept") or payload.get("selected_concept") or "-"
    audience = payload.get("audience", "-")
    asset_display = image_path or "(not generated yet — created after design approval)"

    text = (
        "*Hermes Design Ready*\n\n"
        f"Task: {task_id}\n"
        f"Product: {payload.get('product_type', '-')}\n"
        f"Niche: {niche}\n\n"
        "*Design*\n"
        f"- Title: {title}\n"
        f"- Concept: {concept}\n"
        f"- Audience: {audience}\n\n"
        f"Asset: {asset_display}"
    )
    keyboard = _keyboard([
        [
            ("Approve design", f"approve_design:{task_id}"),
            ("Reject design", f"reject_design:{task_id}"),
            ("Request revision", f"revise_design:{task_id}"),
        ]
    ])

    if image_path and os.path.exists(image_path):
        _send_photo(image_path, caption=text, reply_markup=keyboard)
    else:
        _send_message(text, reply_markup=keyboard)
