"""The conversation journal (WaqMessage): one row per message of the bot's dialogue.

Called from: the gate (the template, after a successful POST),
tasks._send_reply and tasks._send_clarify (after a successful POST),
tasks.process_reply (an inbound message matched to a lead, before it is
classified) and the warmup dialogue (warmup.py: every message it sent and
every inbound message routed to it).

Hard rule: the journal never breaks or delays the bot.
- Not a single journal query runs inside the caller's transaction or under its
  row locks: every write is queued with transaction.on_commit() (run at once
  when there is no transaction) and runs in its own transaction. A failing
  journal query can therefore never abort the gate's or a reply's transaction.
- What is journaled is taken from the payload that actually went to Graph.
- An expected duplicate (the same wamid in the same direction) is an
  INSERT ... ON CONFLICT DO NOTHING: no database error, so nothing (and no
  customer text) lands in the PostgreSQL error log.
- Every function here swallows its own exceptions; only the exception type (and
  HTTP status, if any) goes to the log, never a message text.
"""

import logging

from django.db import transaction

from . import alerts
from .models import WaqMessage

logger = logging.getLogger("django")

MEDIA_TYPES = ("image", "audio", "voice", "video", "document", "sticker")
MAX_TYPE = 32


def button_line(labels):
    """`[Yes, please] [No, not me]` for the given button labels ('' if none)."""
    return " ".join(f"[{label}]" for label in labels if label)


def _log_failure(exc):
    logger.error("waq: journal write failed: %s", alerts.error_brief(exc))


def _row(lead, direction, kind, wamid="", msg_type="", text="", media_id=""):
    """The unsaved row (no query)."""
    return WaqMessage(
        lead=lead,
        deal_id=getattr(lead, "deal_id", None),
        campaign_id=(getattr(lead, "campaign_id", "") or "")[:64],
        direction=direction,
        kind=kind,
        wamid=str(wamid or "")[:255],
        msg_type=str(msg_type or "")[:MAX_TYPE],
        text=str(text or ""),
        media_id=str(media_id or "")[:255],
    )


def _write(build):
    """Build the row (may query) and insert it, all in a transaction of its own.
    A duplicate (direction, wamid) is skipped by the database. Then the deal's
    dialogue comment is queued for a rebuild (transcript.py). Never raises."""
    try:
        with transaction.atomic():
            row = build()
            WaqMessage.objects.bulk_create([row], ignore_conflicts=True)
    except Exception as exc:
        try:
            _log_failure(exc)
        except Exception:
            pass
        return
    try:
        from . import transcript

        transcript.queue(row.lead_id)
    except Exception as exc:
        try:
            _log_failure(exc)
        except Exception:
            pass


def _after_commit(build):
    """Write after the caller's transaction has committed (at once outside one).
    Never raises."""
    try:
        transaction.on_commit(lambda: _write(build))
    except Exception as exc:
        try:
            _log_failure(exc)
        except Exception:
            pass


def record(lead, direction, kind, wamid="", msg_type="", text="", media_id=""):
    """Queue one journal row for after the commit. Never raises."""
    try:
        row = _row(lead, direction, kind, wamid, msg_type, text, media_id)
    except Exception as exc:
        _log_failure(exc)
        return
    _after_commit(lambda: row)


def template_text(waba_id, name, lang, project, fallback_labels):
    """What the customer saw in the template: the body of the local (synced)
    copy with {{1}} filled in (the value sent to Graph), then the quick-reply
    labels in square brackets. Without a local copy: the template name and the
    project, and the fallback labels (the first line of each settings text).
    Queries the database: called only from the deferred write."""
    from separator.waba.models import Template, TemplateComponent

    template = Template.objects.filter(waba_id=waba_id, name=name, lang=lang).order_by("id").first()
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
        labels = list(fallback_labels)
    line = button_line(labels)
    return f"{body}\n{line}" if line else body


def _first_line(texts):
    return next((line.strip() for line in str(texts or "").splitlines() if line.strip()), "")


def record_template(cfg, lead, payload, wamid):
    """After a successful template POST (confirmation or reminder). Name,
    language and the {{1}} value come from the payload that was sent; the text
    is built (with its queries) only in the deferred write."""
    try:
        template = payload["template"]
        name = str(template.get("name") or "").strip()
        lang = str((template.get("language") or {}).get("code") or "").strip()
        project = ""
        for component in template.get("components") or []:
            if component.get("type") == "body":
                parameters = component.get("parameters") or []
                if parameters:
                    project = str(parameters[0].get("text") or "")
                break
        waba_id = cfg.phone.waba_id if cfg.phone is not None else None  # an id: no query
        fallback_labels = (_first_line(cfg.button_yes_texts), _first_line(cfg.button_no_texts))
    except Exception as exc:
        _log_failure(exc)
        return

    def build():
        text = template_text(waba_id, name, lang, project, fallback_labels)
        return _row(lead, WaqMessage.DIRECTION_OUT, WaqMessage.KIND_TEMPLATE, wamid, "template", text)

    _after_commit(build)


def record_reply(lead, payload, wamid):
    """After a successful bot reply (a plain session text): the body that was sent."""
    try:
        text = payload["text"]["body"]
    except Exception as exc:
        _log_failure(exc)
        return
    record(lead, WaqMessage.DIRECTION_OUT, WaqMessage.KIND_REPLY, wamid, "text", text)


def record_clarify(lead, payload, wamid):
    """After a successful clarifying question: the body and the button titles
    that were sent."""
    try:
        interactive = payload["interactive"]
        text = interactive["body"]["text"]
        titles = [button["reply"]["title"] for button in interactive["action"]["buttons"]]
    except Exception as exc:
        _log_failure(exc)
        return
    line = button_line(titles)
    record(
        lead,
        WaqMessage.DIRECTION_OUT,
        WaqMessage.KIND_CLARIFY,
        wamid,
        "interactive",
        f"{text}\n{line}" if line else text,
    )


def record_dialogue(lead, text, wamid, msg_type):
    """After a successful warmup message: its readable form (the body, the
    [buttons], "Карусель: ..." / "Форма: ..." lines) built from the payload
    that was sent (warmup.Message.readable)."""
    record(lead, WaqMessage.DIRECTION_OUT, WaqMessage.KIND_DIALOGUE, wamid, msg_type, text)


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
        _log_failure(exc)
