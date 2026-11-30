"""The WhatsApp history from before the link, one timeline comment per deal.

On linking WhatsApp sends the old messages in batches (Evolution's
messages.set). The gate keeps only the allowed chats and queues them slimmed
(gate.history_item); store() saves them as HistoryMessage (only numbers that are
in the session's current list, compared in memory).

The history is stored in filter mode "on" and "dry_run" (it comes only once, at
the link). sync() writes the comments only for a session in "on": a session
switched from dry_run to "on" gets them on the next run_schedule.

Which deal: always the CURRENT list (AllowedPhone.deal_id of the number, the
newest deal with an allowed responsible) at the moment of writing. A number no
longer in the list is not written anywhere. If the number's deal changed, the
history goes into the new deal's comment; the comment in the old deal is left
as it is.

sync() writes ONE comment per deal, after a pause (the batches keep coming
for a while): header, Dubai time, who wrote (the broker / the customer), media
as a mark ("[фото]", "[документ: имя]", "[голосовое]"). Cut to 50 000 chars,
the newest messages kept.

Never a second comment: the comment id is kept in HistoryComment; before any
add the deal's comments are searched for ours by the header. A search that hit
the page limit is "unknown", not "absent": no add then, and one alert. An add
is reserved atomically (a conditional UPDATE of HistoryComment), and after an
add without an answer no new add is made for ADD_SETTLE_SECONDS. An unchanged
text is not sent again. Bitrix errors are logged by type and HTTP status only
(crest puts the request, i.e. the customer text, into its exception).

Patterned after separator/waq/transcript.py, whose helpers are reused.
"""

import hashlib
import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger("django")

TZ = ZoneInfo("Asia/Dubai")
HEADER = "История WhatsApp Артёма до подключения (собрано автоматически)"
OWNER_LABEL = "Артём"
CUSTOMER_LABEL = "Клиент"
MAX_COMMENT = 50000
CUT_NOTE = "(начало переписки не поместилось)"
NO_TEXT = "(без текста)"
OWNER_TYPE_DEAL = 2
BITRIX_TIMEOUT_SECONDS = 10
MAX_LIST_PAGES = 20
# The history arrives in batches: the comments are written once it is quiet.
PAUSE_SECONDS = 120
ADD_SETTLE_SECONDS = 900
LAST_BATCH_KEY = "waweb:history:last-batch:{session_pk}"
SEARCH_ALERT = "История WhatsApp Артёма: в сделке {deal_id} не удалось проверить комментарии, запись пропущена"

ADDED = "added"
UPDATED = "updated"
UNCHANGED = "unchanged"
RETRY = "retry"
FAILED = "failed"
WAITING = "waiting"
SKIPPED = "skipped"
UNKNOWN = "unknown"  # our comment may exist beyond the searched pages
STOPPED = "stopped"  # the mode or the list changed during the pass

_UNKNOWN = object()


class _Stopped(Exception):
    """guard() refused right before a write."""


# ------------------------------------------------------------------- storing


def store(session_pk, items):
    """Save the allowed history messages of one batch. Returns how many were
    new. A number not in the current list (or a session not filtered 'on' or
    'dry_run') is not stored. Idempotent: the unique key decides."""
    from .gate import no_nul
    from .models import HistoryMessage, Session
    from .whitelist import session_allowed_map

    session = Session.objects.filter(pk=session_pk).first()
    if session is None or session.filter_mode not in (Session.FILTER_ON, Session.FILTER_DRY_RUN):
        return 0
    allowed = session_allowed_map(session)
    created = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        phone = item.get("phone")
        deal_id = allowed.get(phone)
        if not deal_id:
            continue
        try:
            sent_at = datetime.fromtimestamp(int(item.get("ts")), tz=dt_timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        message_id = no_nul(item.get("id"))[:128]
        if not message_id:
            continue
        _, was_created = HistoryMessage.objects.get_or_create(
            session=session,
            phone=phone,
            message_id=message_id,
            from_me=bool(item.get("from_me")),
            defaults={"deal_id": deal_id, "sent_at": sent_at, "text": no_nul(item.get("text"))},
        )
        created += int(was_created)
    mark_batch(session_pk)
    return created


def mark_batch(session_pk, now=None):
    try:
        from django.core.cache import cache

        cache.set(LAST_BATCH_KEY.format(session_pk=session_pk), (now or timezone.now()).isoformat(), 24 * 3600)
    except Exception:
        pass


def _quiet(session_pk, now):
    try:
        from django.core.cache import cache

        last = cache.get(LAST_BATCH_KEY.format(session_pk=session_pk))
        if not last:
            return True
        return now - datetime.fromisoformat(last) >= timedelta(seconds=PAUSE_SECONDS)
    except Exception:
        return True


# ----------------------------------------------------------------- rendering


def _block(row):
    when = row.sent_at.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    who = OWNER_LABEL if row.from_me else CUSTOMER_LABEL
    text = (row.text or "").strip() or NO_TEXT
    return f"{when} {who}\n{text}"


def render(rows):
    """The comment text for the history rows (oldest first). Too long: the
    newest messages are kept."""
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
    if not kept:  # the newest message alone is too long
        kept = [blocks[-1][: max(room - 2, 0)]]
    return "\n\n".join([HEADER, CUT_NOTE, *kept])


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# ------------------------------------------------------------------- Bitrix


def _find_ours(call_method, appinstance, deal_id, uid):
    """Id of our comment already in the deal, None if it is surely not there,
    _UNKNOWN if the search hit the page limit. Raises if Bitrix gives no
    proper answer (then nothing may be added)."""
    from separator.waq import transcript as waq_transcript

    start = 0
    for _page in range(MAX_LIST_PAGES):
        answer = call_method(
            appinstance,
            "crm.timeline.comment.list",
            {
                "filter": {"ENTITY_ID": deal_id, "ENTITY_TYPE": "deal"},
                "select": ["ID", "COMMENT"],
                "order": {"ID": "ASC"},
                "start": start,
            },
            timeout=BITRIX_TIMEOUT_SECONDS,
            b24_user_id=uid,
        )
        items = answer.get("result") if isinstance(answer, dict) else None
        if not isinstance(items, list):
            raise waq_transcript.UnexpectedAnswer("crm.timeline.comment.list gave no list")
        for item in items:
            if isinstance(item, dict) and str(item.get("COMMENT") or "").startswith(HEADER):
                found = waq_transcript._comment_id({"result": item.get("ID")})
                if found:
                    return found
        if "next" not in answer:
            return None
        next_start = answer.get("next")
        if isinstance(next_start, bool) or not isinstance(next_start, int) or next_start <= start:
            raise waq_transcript.UnexpectedAnswer("crm.timeline.comment.list gave a malformed next")
        start = next_start
    logger.warning("waweb: history comment search stopped after %s pages of deal %s", MAX_LIST_PAGES, deal_id)
    return _UNKNOWN


def _brief(exc):
    from separator.waq import alerts

    return alerts.error_brief(exc)


def _alert_unknown(session, comment, deal_id):
    if comment.search_alerted:
        return
    try:
        from separator.waq import alerts

        text = SEARCH_ALERT.format(deal_id=deal_id)
        chat_id = (session.alert_chat_id or "").strip()
        sent = alerts.send_to_chat(text, chat_id) if chat_id else alerts.send_alert(text)
    except Exception as exc:
        logger.warning("waweb: history search alert failed (%s)", type(exc).__name__)
        return
    if sent:
        comment.search_alerted = True
        comment.save(update_fields=["search_alerted", "updated_at"])


def _reserve_add(comment, now):
    """Take the right to add (atomic: one conditional UPDATE). False if an add
    is already under way or may still land."""
    from .models import HistoryComment

    settle = now - timedelta(seconds=ADD_SETTLE_SECONDS)
    taken = (
        HistoryComment.objects.filter(pk=comment.pk, comment_id__isnull=True)
        .filter(Q(add_attempted_at__isnull=True) | Q(add_attempted_at__lt=settle))
        .update(add_attempted_at=now)
    )
    if taken:
        comment.add_attempted_at = now
    return bool(taken)


def sync_deal(session, deal_id, phones, appinstance, call_method, now=None, guard=None):
    """Write the history of `phones` (the numbers whose current deal this is)
    into the deal's comment. Returns a result code; RETRY means Bitrix did not
    answer properly, STOPPED that guard() said no right before a write (the
    caller stops for this run either way)."""
    from separator.waq import transcript as waq_transcript

    from .models import HistoryComment, HistoryMessage

    now = now or timezone.now()
    rows = list(
        HistoryMessage.objects.filter(session=session, phone__in=sorted(phones)).order_by("sent_at", "id")
    )
    if not rows:
        return SKIPPED
    text = render(rows)
    sha = digest(text)
    last_id = max(row.pk for row in rows)
    comment, _ = HistoryComment.objects.get_or_create(session=session, deal_id=deal_id)
    if comment.comment_id and comment.sha == sha:
        if comment.last_message_id != last_id:
            comment.last_message_id = last_id
            comment.save(update_fields=["last_message_id", "updated_at"])
        return UNCHANGED

    uid = waq_transcript._rest_user_id(appinstance, comment.b24_user_id)

    def saved(comment_id, result):
        comment.comment_id = comment_id
        comment.sha = sha
        comment.last_message_id = last_id
        comment.b24_user_id = uid
        comment.add_attempted_at = None
        comment.search_alerted = False
        comment.save()
        return result

    def allowed_now():
        return guard is None or guard()

    def update(comment_id):
        if not allowed_now():
            raise _Stopped()
        answer = call_method(
            appinstance,
            "crm.timeline.comment.update",
            {"id": comment_id, "ownerTypeId": OWNER_TYPE_DEAL, "ownerId": deal_id, "fields": {"COMMENT": text}},
            timeout=BITRIX_TIMEOUT_SECONDS,
            b24_user_id=uid,
        )
        return waq_transcript._comment_id(answer)

    if comment.comment_id:
        try:
            new_id = update(comment.comment_id)
        except _Stopped:
            return STOPPED
        except Exception as exc:
            if waq_transcript._http_status(exc) == 400 and waq_transcript._bitrix_error_code(exc) == "NOT_FOUND":
                logger.warning("waweb: history comment of deal %s is gone, adding a new one", deal_id)
                comment.comment_id = None
                comment.add_attempted_at = None
                comment.save(update_fields=["comment_id", "add_attempted_at", "updated_at"])
            else:
                logger.error("waweb: history comment update failed for deal %s: %s", deal_id, _brief(exc))
                return RETRY if waq_transcript._http_status(exc) != 400 else FAILED
        else:
            if new_id is None:
                logger.error("waweb: history comment update of deal %s gave no id", deal_id)
                return RETRY
            return saved(new_id, UPDATED)

    try:
        found = _find_ours(call_method, appinstance, deal_id, uid)
    except Exception as exc:
        logger.error("waweb: history comment search failed for deal %s: %s", deal_id, _brief(exc))
        return RETRY
    if found is _UNKNOWN:
        _alert_unknown(session, comment, deal_id)
        return UNKNOWN
    if found:
        try:
            new_id = update(found)
        except _Stopped:
            return STOPPED
        except Exception as exc:
            logger.error("waweb: adopted history comment update failed for deal %s: %s", deal_id, _brief(exc))
            return RETRY
        if new_id is None:
            return RETRY
        return saved(new_id, UPDATED)

    if not allowed_now():
        return STOPPED
    if not _reserve_add(comment, now):
        # The last add got no answer and may still land: wait, then adopt it.
        return WAITING
    HistoryComment.objects.filter(pk=comment.pk).update(b24_user_id=uid)
    try:
        answer = call_method(
            appinstance,
            "crm.timeline.comment.add",
            {"fields": {"ENTITY_ID": deal_id, "ENTITY_TYPE": "deal", "COMMENT": text}},
            timeout=BITRIX_TIMEOUT_SECONDS,
            b24_user_id=uid,
        )
    except Exception as exc:
        logger.error("waweb: history comment add failed for deal %s: %s", deal_id, _brief(exc))
        return RETRY
    new_id = waq_transcript._comment_id(answer)
    if new_id is None:
        logger.error("waweb: history comment add of deal %s gave no id", deal_id)
        return RETRY
    return saved(new_id, ADDED)


def deals_to_write(session, allowed):
    """{deal_id: {phones}}: the current deal of every allowed number that has
    history. Numbers no longer in the list are left out."""
    from .models import HistoryMessage

    with_history = set(
        HistoryMessage.objects.filter(session=session).values_list("phone", flat=True).distinct()
    )
    deals = {}
    for phone in with_history:
        deal_id = allowed.get(phone)
        if deal_id:
            deals.setdefault(deal_id, set()).add(phone)
    return deals


def sync(session_pk, call_method=None, now=None):
    """Write every history comment of the session that is not up to date,
    once the batches have stopped. Never raises. Returns {result: count}
    (or {WAITING: 1})."""
    from .models import Session
    from .whitelist import app_instance, session_allowed_map

    counts = {}
    try:
        now = now or timezone.now()
        session = Session.objects.filter(pk=session_pk).first()
        if session is None or session.filter_mode != Session.FILTER_ON:
            # dry_run keeps the history but never writes to Bitrix.
            return counts
        if not _quiet(session_pk, now):
            return {WAITING: 1}
        deals = deals_to_write(session, session_allowed_map(session))
        if not deals:
            return counts
        start_version = session.allowed_version

        def guard():
            # Read fresh before every write: still "on", the same list (a new
            # version ends the pass; the next run_schedule starts over), not
            # expired.
            from .whitelist import is_fresh

            row = (
                Session.objects.filter(pk=session_pk)
                .values("filter_mode", "allowed_version", "allowed_refreshed_at")
                .first()
            )
            return (
                row is not None
                and row["filter_mode"] == Session.FILTER_ON
                and row["allowed_version"] == start_version
                and is_fresh(row["allowed_refreshed_at"])
            )

        appinstance = app_instance(session)
        if appinstance is None:
            logger.error("waweb: history comments not written for session %s: no Bitrix app instance", session_pk)
            return {FAILED: len(deals)}
        if call_method is None:
            from separator.bitrix.crest import call_method
        for deal_id in sorted(deals):
            if not guard():
                counts[STOPPED] = counts.get(STOPPED, 0) + 1
                break
            result = sync_deal(session, deal_id, deals[deal_id], appinstance, call_method, now=now, guard=guard)
            if result != UNCHANGED:
                counts[result] = counts.get(result, 0) + 1
            if result in (RETRY, STOPPED):
                break  # a sick Bitrix or a changed list: the next run starts over
    except Exception as exc:
        logger.error("waweb: history sync failed for session %s: %s", session_pk, type(exc).__name__)
    return counts
