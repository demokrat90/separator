"""The whole WhatsApp dialogue of the bot in ONE timeline comment of the deal.

Alexander's request of 30.11.2026: the manager must see the conversation in the
deal at once, starting with the template the bot sent (the template itself never
reaches the open line: it goes straight to Graph).

The comment is rebuilt from the journal (WaqMessage) after every new journal row
and written over the same comment with crm.timeline.comment.update. Its id (and
a hash of the last text sent) is kept in one WaqEvent of kind "transcript".

Rules:
- The sync runs only as a task on the waq queue (one worker slot): two syncs of
  one lead never run at the same time, so a deal never gets two comments from a
  race.
- Nothing here breaks or delays the bot or the journal: queueing goes through
  hooks.publish (1 s broker timeouts, no retries) after the journal row has
  committed, and every error is swallowed.
- The comment carries customer text, and crest.call_method puts the request into
  its exception text: errors are logged and stored by type and HTTP status only.
- An unchanged text is not sent again.
- Bitrix refuses the update with 400 / 404 (the comment was deleted or cannot be
  edited): a new comment is added and its id kept. Anything else (timeout, 5xx,
  plan or token errors) is retried later by the task and never adds a second
  comment.
"""

import hashlib
import logging
from zoneinfo import ZoneInfo

from . import alerts
from .models import WaqEvent, WaqLead, WaqMessage, WaqSettings

logger = logging.getLogger("django")

TZ = ZoneInfo("Asia/Dubai")
HEADER = "Переписка WhatsApp (комментарий ведёт бот, правки в нём затрутся)"
# Bitrix stores the comment as text; a long dialogue keeps its latest messages.
MAX_COMMENT = 50000
CUT_NOTE = "(начало переписки не поместилось; полная выгрузка: waq_export_messages)"
OWNER_TYPE_DEAL = 2

OUT_LABELS = {
    WaqMessage.KIND_TEMPLATE: "Бот → клиенту, шаблон",
    WaqMessage.KIND_REPLY: "Бот → клиенту",
    WaqMessage.KIND_CLARIFY: "Бот → клиенту, переспрос",
}
IN_TYPES = {
    "text": "",
    "button": "кнопка",
    "interactive": "кнопка",
    "image": "фото",
    "video": "видео",
    "audio": "аудио",
    "voice": "голосовое",
    "document": "документ",
    "sticker": "стикер",
}
NO_TEXT = "(без текста)"

# Results of sync().
ADDED = "added"
UPDATED = "updated"
UNCHANGED = "unchanged"
RETRY = "retry"
SKIPPED = "skipped"
FAILED = "failed"


# ------------------------------------------------------------------ rendering


def _label(row):
    if row.direction == WaqMessage.DIRECTION_OUT:
        return OUT_LABELS.get(row.kind, "Бот → клиенту")
    kind = IN_TYPES.get(row.msg_type, row.msg_type or "")
    return f"Клиент, {kind}" if kind else "Клиент"


def _block(row):
    when = row.created_at.astimezone(TZ).strftime("%d.%m %H:%M")
    text = (row.text or "").strip() or NO_TEXT
    return f"{when} {_label(row)}\n{text}"


def render(rows):
    """The comment text for the journal rows (oldest first)."""
    blocks = [_block(row) for row in rows]
    text = "\n\n".join([HEADER, *blocks])
    if len(text) <= MAX_COMMENT:
        return text
    room = MAX_COMMENT - len(HEADER) - len(CUT_NOTE) - 4
    kept = []
    size = 0
    for block in reversed(blocks):
        size += len(block) + 2
        if size > room:
            break
        kept.append(block)
    kept.reverse()
    if not kept:  # the latest message alone is longer than the limit
        kept = [blocks[-1][:room]]
    return "\n\n".join([HEADER, CUT_NOTE, *kept])


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# -------------------------------------------------------------------- queueing


def _publish(lead_id):
    from . import hooks, tasks

    hooks.publish(tasks.sync_transcript, [lead_id])


def queue(lead_id):
    """Queue a sync of the lead's comment. Never raises."""
    if not lead_id:
        return
    try:
        _publish(lead_id)
    except Exception as exc:
        try:
            logger.error("waq: transcript sync not queued for lead %s: %s", lead_id, alerts.error_brief(exc))
        except Exception:
            pass



# ------------------------------------------------------------------------ sync


def _record_failure(lead, step, exc_or_text):
    brief = exc_or_text if isinstance(exc_or_text, str) else alerts.error_brief(exc_or_text)
    logger.error("waq: transcript %s failed for deal %s: %s", step, lead.deal_id, brief)
    try:
        WaqEvent.objects.create(
            lead=lead,
            kind=WaqEvent.KIND_BITRIX_ERROR,
            data={"deal_id": lead.deal_id, "error": f"transcript {step}: {brief}"[:1000]},
        )
    except Exception as exc:
        logger.error("waq: could not record a transcript failure: %s", type(exc).__name__)


def _comment_id(answer):
    result = answer.get("result") if isinstance(answer, dict) else None
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return result
    if isinstance(result, str) and result.isdigit():
        return int(result)
    return None


def _http_status(exc):
    brief = alerts.error_brief(exc)
    marker = "(HTTP "
    if marker not in brief:
        return None
    try:
        return int(brief.split(marker, 1)[1].rstrip(")"))
    except ValueError:
        return None


def _save(event, lead, comment_id, digest):
    data = {"deal_id": lead.deal_id, "comment_id": comment_id, "sha": digest}
    if event is None:
        WaqEvent.objects.create(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT, data=data)
    else:
        event.data = data
        event.save(update_fields=["data"])


def sync(lead_id):
    """Write the lead's dialogue into its deal comment. Returns one of the
    result codes above; RETRY means a later attempt may succeed. Never raises."""
    lead = None
    try:
        lead = WaqLead.objects.filter(pk=lead_id).first()
        if lead is None or not lead.deal_id:
            return SKIPPED
        rows = list(WaqMessage.objects.filter(lead_id=lead.pk).order_by("created_at", "id"))
        if not rows:
            return SKIPPED
        text = render(rows)
        digest = _digest(text)
        event = WaqEvent.objects.filter(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT).order_by("-id").first()
        data = event.data if event is not None and isinstance(event.data, dict) else {}
        comment_id = data.get("comment_id")
        if comment_id and data.get("sha") == digest:
            return UNCHANGED

        from separator.bitrix.crest import call_method

        from . import tasks

        cfg = (
            WaqSettings.objects.select_related("phone", "phone__line", "phone__line__portal")
            .filter(pk=WaqSettings.SINGLETON_PK)
            .first()
        ) or WaqSettings.load()
        appinstance = tasks._app_instance(cfg)
        if appinstance is None:
            _record_failure(lead, "setup", "no Bitrix app instance for the sender line")
            return FAILED

        if comment_id:
            try:
                answer = call_method(
                    appinstance,
                    "crm.timeline.comment.update",
                    {
                        "id": comment_id,
                        "ownerTypeId": OWNER_TYPE_DEAL,
                        "ownerId": lead.deal_id,
                        "fields": {"COMMENT": text},
                    },
                )
                # Bitrix may answer with a new id (a comment bound to several items).
                _save(event, lead, _comment_id(answer) or comment_id, digest)
                return UPDATED
            except Exception as exc:
                if _http_status(exc) not in (400, 404):
                    _record_failure(lead, "update", exc)
                    return RETRY
                # The comment is gone or cannot be edited: a new one below.
                logger.warning(
                    "waq: transcript comment %s of deal %s refused (%s), adding a new one",
                    comment_id,
                    lead.deal_id,
                    alerts.error_brief(exc),
                )

        try:
            answer = call_method(
                appinstance,
                "crm.timeline.comment.add",
                {"fields": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal", "COMMENT": text}},
            )
        except Exception as exc:
            _record_failure(lead, "add", exc)
            return RETRY
        new_id = _comment_id(answer)
        if new_id is None:
            _record_failure(lead, "add", "Bitrix gave no comment id")
            return FAILED
        _save(event, lead, new_id, digest)
        return ADDED
    except Exception as exc:
        if lead is not None:
            _record_failure(lead, "sync", exc)
        else:
            logger.error("waq: transcript sync failed for lead %s: %s", lead_id, alerts.error_brief(exc))
        return RETRY
