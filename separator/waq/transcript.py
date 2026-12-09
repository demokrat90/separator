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
- Never a second comment: before any add the deal's comments are searched for
  ours (by the header), so a lost answer or a failed save is adopted, not
  duplicated. A refused update adds a new comment only for NOT_FOUND (the
  comment was deleted); any other refusal (ACCESS_DENIED, ...) is a failure.
  Timeouts, 5xx and plan / token errors are retried and never add.
- Bitrix calls time out after 10 s, and after a timeout, a connection error, a
  5xx or a plan / token refusal every sync skips Bitrix for PAUSE_SECONDS: the
  waq slot is shared with the bot, a sick Bitrix costs it one slow call per
  pause. The pause also lets a timed-out request finish on Bitrix's side before
  anything is sent again.
- After an add attempt without an answer no new add is made for
  ADD_SETTLE_SECONDS: the first one may still land (it is then adopted).
- A sync that was never queued (broker down) or ran out of retries is picked up
  by run_schedule (stale_lead_ids): the journal stays the source of truth.
- Only one consumer of the waq queue (one worker, concurrency 1) is assumed.
- Every call of one deal's sync goes as one Bitrix user (the author of the
  comment, kept in the event): crest would otherwise repeat a failed POST as the
  next admin (a second add), and only the author may update a comment.
"""

import hashlib
import logging
import re
from zoneinfo import ZoneInfo

from . import alerts
from .models import WaqEvent, WaqLead, WaqMessage, WaqSettings

logger = logging.getLogger("django")

TZ = ZoneInfo("Asia/Dubai")
HEADER = "Переписка WhatsApp (комментарий ведёт бот, правки в нём затрутся)"
# Bitrix stores the comment as text; a long dialogue keeps its latest messages.
MAX_COMMENT = 50000
CUT_NOTE = "(середина переписки не поместилась; полная выгрузка: waq_export_messages)"
OWNER_TYPE_DEAL = 2
BITRIX_TIMEOUT_SECONDS = 10
# Pages of crm.timeline.comment.list (50 each) searched for our comment. It is
# added with the template, right after the deal is created: on the first page.
MAX_LIST_PAGES = 10
# run_schedule re-checks the leads whose journal moved this recently.
RESYNC_WINDOW_HOURS = 7 * 24
PAUSE_KEY = "waq:transcript:bitrix-pause"
PAUSE_SECONDS = 300
ADD_SETTLE_SECONDS = 900
# run_schedule queues at most this many lagging deals per run.
MAX_RESYNC_PER_RUN = 20

OUT_LABELS = {
    WaqMessage.KIND_TEMPLATE: "Бот → клиенту, шаблон",
    WaqMessage.KIND_REPLY: "Бот → клиенту",
    WaqMessage.KIND_CLARIFY: "Бот → клиенту, переспрос",
    WaqMessage.KIND_DIALOGUE: "Бот → клиенту, прогрев",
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
    """The comment text for the journal rows (oldest first). Too long: the first
    message (the template) and the latest ones stay, the middle is cut."""
    blocks = [_block(row) for row in rows]
    text = "\n\n".join([HEADER, *blocks])
    if len(text) <= MAX_COMMENT:
        return text
    room = MAX_COMMENT - len(HEADER) - len(CUT_NOTE) - 4
    first = blocks[0][: room // 2]
    room -= len(first) + 2
    kept = []
    size = 0
    for block in reversed(blocks[1:]):
        size += len(block) + 2
        if size > room:
            break
        kept.append(block)
    kept.reverse()
    if not kept and len(blocks) > 1:  # the latest message alone is too long
        kept = [blocks[-1][: max(room - 2, 0)]]
    return "\n\n".join([HEADER, first, CUT_NOTE, *kept])


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# -------------------------------------------------------------------- queueing


def _publish(lead_id, retry=True):
    from . import hooks, tasks

    hooks.publish(tasks.sync_transcript, [lead_id] if retry else [lead_id, False])


def queue(lead_id, retry=True):
    """Queue a sync of the lead's comment (retry=False: the task does not retry
    by itself). Never raises."""
    if not lead_id:
        return False
    try:
        _publish(lead_id, retry)
        return True
    except Exception as exc:
        try:
            logger.error("waq: transcript sync not queued for lead %s: %s", lead_id, alerts.error_brief(exc))
        except Exception:
            pass
        return False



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
    """A positive comment id from a Bitrix answer, else None."""
    result = answer.get("result") if isinstance(answer, dict) else None
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return result if result > 0 else None
    if isinstance(result, str) and result.isdigit():
        return int(result) or None
    return None


_ERROR_CODE = re.compile(r'"error"\s*:\s*"([A-Za-z0-9_]{1,64})"')


def _bitrix_error_code(exc):
    """Bitrix's error code from a crest exception ("...status 400, response:
    {...} method: ... data:{...}"). Only the response part is searched: the
    request data after " method: " carries customer text."""
    head = str(exc).split(" method: ", 1)[0]
    match = _ERROR_CODE.search(head)
    return match.group(1) if match else None


def _http_status(exc):
    brief = alerts.error_brief(exc)
    marker = "(HTTP "
    if marker not in brief:
        return None
    try:
        return int(brief.split(marker, 1)[1].rstrip(")"))
    except ValueError:
        return None


def _save(event, lead, comment_id, digest, last_message_id, b24_user_id=None):
    data = {
        "deal_id": lead.deal_id,
        "comment_id": comment_id,
        "sha": digest,
        "last_message_id": last_message_id,
        "b24_user_id": b24_user_id,
    }
    if event is None:
        WaqEvent.objects.create(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT, data=data)
    else:
        event.data = data
        event.save(update_fields=["data"])


class UnexpectedAnswer(Exception):
    """Bitrix answered 200 with something that is not a list of comments."""


def _find_ours(call_method, appinstance, lead, b24_user_id):
    """Id of our comment already in the deal (a lost answer, a failed save), or
    None. Raises if Bitrix does not give a proper answer: then nothing may be
    added."""
    start = 0
    for _page in range(MAX_LIST_PAGES):
        answer = call_method(
            appinstance,
            "crm.timeline.comment.list",
            {
                "filter": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal"},
                "select": ["ID", "COMMENT"],
                "order": {"ID": "ASC"},
                "start": start,
            },
            timeout=BITRIX_TIMEOUT_SECONDS,
            b24_user_id=b24_user_id,
        )
        items = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(items, list):
            raise UnexpectedAnswer("crm.timeline.comment.list gave no list")
        for item in items:
            if isinstance(item, dict) and str(item.get("COMMENT") or "").startswith(HEADER):
                found = _comment_id({"result": item.get("ID")})
                if found:
                    return found
        next_start = answer.get("next")
        if not isinstance(next_start, int) or next_start <= start:
            return None
        start = next_start
    # Ours is added with the template, among the deal's first comments: not on
    # the first pages = not there.
    logger.warning("waq: transcript search stopped after %s pages of deal %s", MAX_LIST_PAGES, lead.deal_id)
    return None


# --------------------------------------------------------------------- pausing


def _paused():
    try:
        from django.core.cache import cache

        return bool(cache.get(PAUSE_KEY))
    except Exception:
        return False


def _pause_if_sick(exc):
    """Bitrix is slow, down or refusing the app (not a refusal of this one
    request): every sync skips it for PAUSE_SECONDS."""
    status = _http_status(exc)
    if status is not None and status < 500 and status not in (401, 403):
        return
    try:
        from django.core.cache import cache

        cache.set(PAUSE_KEY, 1, PAUSE_SECONDS)
    except Exception:
        pass


def _mark_add_attempt(event, lead, now, b24_user_id):
    data = {
        "deal_id": lead.deal_id,
        "comment_id": None,
        "add_attempted_at": now.isoformat(),
        "b24_user_id": b24_user_id,
    }
    if event is None:
        return WaqEvent.objects.create(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT, data=data)
    event.data = data
    event.save(update_fields=["data"])
    return event


def _recent_add_attempt(data, now):
    from datetime import datetime, timedelta

    try:
        attempted = datetime.fromisoformat(str(data.get("add_attempted_at") or ""))
    except ValueError:
        return False
    return now - attempted < timedelta(seconds=ADD_SETTLE_SECONDS)


def _rest_user_id(appinstance, stored):
    """The Bitrix user (pk) every call of this deal goes as: the stored author
    if still known, else the first active admin with a token. None: crest's own
    choice (no such user found)."""
    try:
        from separator.bitrix.models import User

        if stored and User.objects.filter(id=stored, credentials__app_instance=appinstance).exists():
            return stored
        user = (
            appinstance.portal.users.filter(admin=True, active=True, credentials__app_instance=appinstance)
            .order_by("id")
            .first()
        )
        return user.id if user is not None else None
    except Exception as exc:
        logger.warning("waq: transcript Bitrix user not resolved: %s", type(exc).__name__)
        return None


def sync(lead_id):
    """Write the lead's dialogue into its deal comment. Returns one of the
    result codes above; RETRY means a later attempt may succeed. Never raises."""
    return _sync(lead_id, may_adopt=True)


def _sync(lead_id, may_adopt):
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
        last_message_id = max(row.pk for row in rows)
        event = WaqEvent.objects.filter(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT).order_by("-id").first()
        data = event.data if event is not None and isinstance(event.data, dict) else {}
        comment_id = data.get("comment_id")
        if comment_id and data.get("sha") == digest:
            if data.get("last_message_id") != last_message_id:
                _save(event, lead, comment_id, digest, last_message_id, data.get("b24_user_id"))
            return UNCHANGED

        if _paused():
            logger.info("waq: transcript of deal %s waits: Bitrix calls are paused", lead.deal_id)
            return RETRY

        from django.utils import timezone
        from separator.bitrix.crest import call_method

        from . import tasks

        now = timezone.now()
        cfg = (
            WaqSettings.objects.select_related("phone", "phone__line", "phone__line__portal")
            .filter(pk=WaqSettings.SINGLETON_PK)
            .first()
        ) or WaqSettings.load()
        appinstance = tasks._app_instance(cfg)
        if appinstance is None:
            _record_failure(lead, "setup", "no Bitrix app instance for the sender line")
            return FAILED
        uid = _rest_user_id(appinstance, data.get("b24_user_id"))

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
                    timeout=BITRIX_TIMEOUT_SECONDS,
                    b24_user_id=uid,
                )
            except Exception as exc:
                if _http_status(exc) != 400:
                    _pause_if_sick(exc)
                    _record_failure(lead, "update", exc)
                    return RETRY
                code = _bitrix_error_code(exc)
                if code != "NOT_FOUND":
                    _record_failure(lead, "update", f"{alerts.error_brief(exc)} {code or 'no code'}")
                    return FAILED
                # The comment was deleted: a new one below.
                logger.warning("waq: transcript comment %s of deal %s is gone, adding a new one", comment_id, lead.deal_id)
                comment_id = None
            else:
                # The id of the updated comment; a new one if it was bound to several items.
                new_id = _comment_id(answer)
                if new_id is None:
                    _record_failure(lead, "update", "Bitrix gave no comment id")
                    return RETRY
                _save(event, lead, new_id, digest, last_message_id, uid)
                return UPDATED

        if may_adopt:
            try:
                found = _find_ours(call_method, appinstance, lead, uid)
            except Exception as exc:
                if not isinstance(exc, UnexpectedAnswer):
                    _pause_if_sick(exc)
                _record_failure(lead, "list", exc)
                return RETRY
            if found:
                # Ours is already there: adopt it and write the current text over
                # it (once: an adopted comment that is gone gets a new one).
                _save(event, lead, found, "", 0, uid)
                return _sync(lead_id, may_adopt=False)

        if may_adopt and _recent_add_attempt(data, now):
            # The last add got no answer and may still land: wait, then adopt it.
            logger.info("waq: transcript of deal %s waits for an unanswered add", lead.deal_id)
            return RETRY
        event = _mark_add_attempt(event, lead, now, uid)
        try:
            answer = call_method(
                appinstance,
                "crm.timeline.comment.add",
                {"fields": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal", "COMMENT": text}},
                timeout=BITRIX_TIMEOUT_SECONDS,
                b24_user_id=uid,
            )
        except Exception as exc:
            _pause_if_sick(exc)
            _record_failure(lead, "add", exc)
            return RETRY
        new_id = _comment_id(answer)
        if new_id is None:
            _record_failure(lead, "add", "Bitrix gave no comment id")
            return RETRY
        _save(event, lead, new_id, digest, last_message_id, uid)
        return ADDED
    except Exception as exc:
        if lead is not None:
            _record_failure(lead, "sync", exc)
        else:
            logger.error("waq: transcript sync failed for lead %s: %s", lead_id, alerts.error_brief(exc))
        return RETRY


def stale_lead_ids(now):
    """Leads whose journal moved in the last RESYNC_WINDOW_HOURS and whose deal
    comment does not yet hold the latest journal row (never synced, broker down,
    retries used up)."""
    from datetime import timedelta

    from django.db.models import Max

    since = now - timedelta(hours=RESYNC_WINDOW_HOURS)
    latest = dict(
        WaqMessage.objects.filter(lead__isnull=False, lead__deal_id__isnull=False)
        .values("lead_id")
        .annotate(last=Max("id"), moved=Max("created_at"))
        .filter(moved__gte=since)
        .values_list("lead_id", "last")
    )
    if not latest:
        return []
    synced = {}
    for event in WaqEvent.objects.filter(kind=WaqEvent.KIND_TRANSCRIPT, lead_id__in=list(latest)).order_by("id"):
        data = event.data if isinstance(event.data, dict) else {}
        synced[event.lead_id] = data.get("last_message_id")
    # Newest first: a few deals that keep failing never hold back the fresh ones.
    return sorted((lead_id for lead_id, last in latest.items() if synced.get(lead_id) != last), reverse=True)
