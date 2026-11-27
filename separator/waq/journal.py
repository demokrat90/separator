"""The conversation journal (WaqMessage): one row per message of the bot's dialogue.

Called from four places only: the gate (the template, after a successful POST),
tasks._send_reply and tasks._send_clarify (after a successful POST) and
tasks.process_reply (an inbound message matched to a lead, before it is
classified).

Hard rule: the journal never breaks or delays the bot. Every function here
swallows its own exceptions; the write runs in its own savepoint, so a database
error cannot poison the caller's transaction; only the exception type (and HTTP
status, if any) goes to the log, never a message text.
"""

import logging

from django.db import IntegrityError, transaction

from . import alerts, flows
from .models import WaqMessage

logger = logging.getLogger("django")

MEDIA_TYPES = ("image", "audio", "video", "document", "sticker")
MAX_TYPE = 32


def button_line(labels):
    """`[Yes, please] [No, not me]` for the given button labels ('' if none)."""
    return " ".join(f"[{label}]" for label in labels if label)


def record(lead, direction, kind, wamid="", msg_type="", text="", media_id=""):
    """Write one journal row. Returns the row, or None if it was skipped
    (duplicate wamid in the same direction) or could not be written. Never raises."""
    try:
        values = {
            "lead": lead,
            "deal_id": getattr(lead, "deal_id", None),
            "campaign_id": (getattr(lead, "campaign_id", "") or "")[:64],
            "direction": direction,
            "kind": kind,
            "wamid": str(wamid or "")[:255],
            "msg_type": str(msg_type or "")[:MAX_TYPE],
            "text": str(text or ""),
            "media_id": str(media_id or "")[:255],
        }
        try:
            with transaction.atomic():  # a savepoint when the caller is in a transaction
                return WaqMessage.objects.create(**values)
        except IntegrityError:
            if values["wamid"] and WaqMessage.objects.filter(direction=direction, wamid=values["wamid"]).exists():
                return None  # the same message again: skipped silently
            raise
    except Exception as exc:
        logger.error("waq: journal write failed: %s", alerts.error_brief(exc))
        return None


def template_text(cfg, lead, kind):
    """What the customer saw in the template: the body of the local (synced)
    copy with {{1}} filled in, then the quick-reply labels in square brackets.
    Without a local copy: the template name and the project, and the labels
    from the settings (the first line of each button text)."""
    from separator.waba.models import Template, TemplateComponent

    project = (lead.project or "").strip() or flows.effective(cfg, lead).project_fallback
    name = (cfg.template_for(kind) or "").strip()
    waba_id = cfg.phone.waba_id if cfg.phone is not None else None
    template = (
        Template.objects.filter(waba_id=waba_id, name=name, lang=(cfg.template_language or "").strip())
        .order_by("id")
        .first()
    )
    body = ""
    labels = []
    if template is not None:
        body_component = TemplateComponent.objects.filter(template=template, type="BODY").order_by("index").first()
        body = ((body_component.text if body_component else "") or "").replace("{{1}}", project)
        buttons_component = TemplateComponent.objects.filter(template=template, type="BUTTONS").first()
        if buttons_component is not None:
            labels = [
                button.text
                for button in buttons_component.buttons.filter(type="QUICK_REPLY").order_by("index")
                if button.text
            ]
    if not body:
        body = f"[template {name}] {project}".strip()
    if not labels:
        for texts in (cfg.button_yes_texts, cfg.button_no_texts):
            labels.append(next((line.strip() for line in str(texts or "").splitlines() if line.strip()), ""))
    line = button_line(labels)
    return f"{body}\n{line}" if line else body


def record_template(cfg, lead, kind, wamid):
    """After a successful template POST (confirmation or reminder)."""
    try:
        text = template_text(cfg, lead, kind)
        record(lead, WaqMessage.DIRECTION_OUT, WaqMessage.KIND_TEMPLATE, wamid, "template", text)
    except Exception as exc:
        logger.error("waq: journal write failed: %s", alerts.error_brief(exc))


def record_reply(lead, text, wamid):
    """After a successful bot reply (a plain session text)."""
    record(lead, WaqMessage.DIRECTION_OUT, WaqMessage.KIND_REPLY, wamid, "text", text)


def record_clarify(lead, text, buttons, wamid):
    """After a successful clarifying question: its text and the button labels."""
    line = button_line(buttons)
    record(
        lead,
        WaqMessage.DIRECTION_OUT,
        WaqMessage.KIND_CLARIFY,
        wamid,
        "interactive",
        f"{text}\n{line}" if line else text,
    )


def record_inbound(lead, message):
    """An inbound message matched to the lead, as slimmed by the hook: the text
    as written, the title for a button, type + media id + caption for media,
    only the type for anything else."""
    try:
        mtype = message.get("type")
        if mtype in MEDIA_TYPES:
            text = message.get("caption") or ""
        else:
            text = message.get("text") or ""
        record(
            lead,
            WaqMessage.DIRECTION_IN,
            WaqMessage.KIND_INBOUND,
            message.get("id"),
            mtype,
            text,
            message.get("media_id") or "",
        )
    except Exception as exc:
        logger.error("waq: journal write failed: %s", alerts.error_brief(exc))
