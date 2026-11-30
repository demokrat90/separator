"""The chat filter at the Evolution webhook (EventsHandler.create).

A broker's personal WhatsApp is linked as a companion device: every chat of
the phone reaches the webhook. Only chats with customers whose deal belongs to
an allowed responsible (Session.allowed_responsible_ids, kept in AllowedPhone
by separator.waweb.whitelist) may go any further. Everything else is dropped
right here: it never reaches Celery / Redis, the database or the logs.

Rules:
- connection.update always passes (session state, QR, alerts).
- messages.upsert / send.message: the customer's number is taken from the key
  (remoteJidAlt for a LID-addressed chat). Groups, statuses, broadcasts,
  newsletters and a chat without a phone number (a bare LID) are always
  dropped while the filter is on or in dry run.
- messages.set (the history WhatsApp sends on linking): filtered message by
  message; only allowed ones are queued, slimmed to what the deal comment needs.
  This happens in "on" AND in "dry_run": the history comes only once, when the
  phone is linked, so it is kept from a dry run too (the deal comments are
  written only once the session is "on", see history.sync).
- Session.filter_mode: "on" queues allowed chats; "dry_run" queues no live
  message (only the counters move) but keeps the allowed history; "off" is the
  old behaviour (everything but the history).
- Counters: Redis INCR per session, day, live/history and allowed/denied. No
  number and no text is ever logged or counted.
- Nothing here calls Evolution or Bitrix: one indexed query per event.

Event format (Evolution API 2.3.8, see the build report for file references):
{"event": "messages.upsert", "instance": "<Session.session>", "data": {...},
 "sender": "<own jid>", "date_time": ..., "server_url": ..., "apikey": ...}.
messages.set carries a list of messages in "data".
"""

import logging
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger("django")

EVENT_CONNECTION = "connection.update"
EVENT_UPSERT = "messages.upsert"
EVENT_SEND = "send.message"
EVENT_HISTORY = "messages.set"
LIVE_EVENTS = (EVENT_UPSERT, EVENT_SEND)
# Filter modes that keep the allowed history (dry_run included: it comes once).
HISTORY_MODES = ("on", "dry_run")

COUNTER_TZ = ZoneInfo("Asia/Dubai")
COUNTER_TTL_SECONDS = 40 * 24 * 3600
# A base64 attachment larger than this is not carried through the Celery queue
# (Redis runs with 256 MB and noeviction); the worker downloads it instead.
MAX_INLINE_BASE64 = 4 * 1024 * 1024
# Allowed history messages per queued task.
HISTORY_CHUNK = 500
HISTORY_TEXT_MAX = 4000

PHONE_RE = re.compile(r"\d{7,15}")
PHONE_SERVERS = ("s.whatsapp.net", "c.us")

# Results of handle() (for tests and the view; never logged with data).
QUEUED = "queued"
DROPPED = "dropped"
COUNTED = "counted"
IGNORED = "ignored"


# ------------------------------------------------------------------ numbers


def digits(value):
    """A phone as digits only (the form of a WhatsApp JID): '+968 9810-9533' ->
    '96898109533'. A leading international '00' is dropped. '' if none."""
    result = re.sub(r"\D", "", str(value or ""))
    if result.startswith("00"):
        result = result[2:]
    return result


def peer_number(key):
    """The customer's number of a one-to-one chat from a message key, or None
    (group, status, broadcast, newsletter, LID without a phone, junk).

    The same choice as event_processor: remoteJidAlt when the chat is
    LID-addressed, else remoteJid."""
    if not isinstance(key, dict):
        return None
    jid = key.get("remoteJid") or ""
    if not isinstance(jid, str):
        return None
    if key.get("addressingMode") == "lid" or jid.endswith("@lid"):
        alt = key.get("remoteJidAlt")
        if isinstance(alt, str) and alt:
            jid = alt
    user, _, server = jid.partition("@")
    if server not in PHONE_SERVERS:
        return None
    user = user.split(":", 1)[0]
    if not PHONE_RE.fullmatch(user):
        return None
    return user


# ----------------------------------------------------------------- counters


def _count(session_uuid, scope, allowed, amount=1):
    if amount <= 0:
        return
    try:
        from . import utils

        day = datetime.now(COUNTER_TZ).strftime("%Y-%m-%d")
        verdict = "allowed" if allowed else "denied"
        key = f"waweb:gate:{session_uuid}:{day}:{scope}:{verdict}"
        pipe = utils.redis_client.pipeline()
        pipe.incrby(key, amount)
        pipe.expire(key, COUNTER_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:
        logger.warning("waweb gate: counter not updated (%s)", type(exc).__name__)


def counters(session_uuid, day):
    """{scope:verdict: count} of one day (YYYY-MM-DD, Dubai)."""
    from . import utils

    result = {}
    for scope in ("live", "history"):
        for verdict in ("allowed", "denied"):
            value = utils.redis_client.get(f"waweb:gate:{session_uuid}:{day}:{scope}:{verdict}")
            result[f"{scope}:{verdict}"] = int(value or 0)
    return result


# ------------------------------------------------------------------ queueing


def _queue_event(event_data):
    from . import tasks

    # The event may carry customer text: keep it out of the task-sent /
    # task-received events and the result backend.
    tasks.event_processor.apply_async(args=[event_data], argsrepr="(redacted)", kwargsrepr="{}")


def _queue_history(session_pk, items):
    from . import tasks

    for start in range(0, len(items), HISTORY_CHUNK):
        tasks.store_history.apply_async(
            args=[session_pk, items[start : start + HISTORY_CHUNK]], argsrepr="(redacted)", kwargsrepr="{}"
        )


# ------------------------------------------------------------------- history


def _unwrap(message, msg_type):
    """Inner message of ephemeral / view-once wrappers: (message, type)."""
    for _ in range(3):
        if msg_type not in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage"):
            break
        inner = (message.get(msg_type) or {}).get("message") or {}
        if not isinstance(inner, dict) or not inner:
            break
        message = inner
        msg_type = next(
            (name for name in inner if name == "conversation" or name.endswith("Message")),
            msg_type,
        )
    return message, msg_type


def history_text(msg_type, message):
    """What the deal comment shows for one message: its text, or a media mark
    with the caption. None for service messages (protocol, key distribution)."""
    if not isinstance(message, dict):
        return None
    msg_type = msg_type or ""
    message, msg_type = _unwrap(message, msg_type)
    body = message.get(msg_type) if isinstance(message.get(msg_type), dict) else {}

    def with_caption(mark):
        caption = (body.get("caption") or "").strip()
        return f"{mark} {caption}" if caption else mark

    if msg_type == "conversation":
        return message.get("conversation") or ""
    if msg_type == "extendedTextMessage":
        return body.get("text") or ""
    if msg_type == "imageMessage":
        return with_caption("[фото]")
    if msg_type == "videoMessage":
        return with_caption("[видео]")
    if msg_type == "ptvMessage":
        return "[видеосообщение]"
    if msg_type == "audioMessage":
        return "[голосовое]" if body.get("ptt") else "[аудио]"
    if msg_type == "documentMessage":
        name = (body.get("fileName") or body.get("title") or "").strip()
        return with_caption(f"[документ: {name}]" if name else "[документ]")
    if msg_type == "stickerMessage":
        return "[стикер]"
    if msg_type in ("locationMessage", "liveLocationMessage"):
        return "[геолокация]"
    if msg_type == "contactMessage":
        name = (body.get("displayName") or "").strip()
        return f"[контакт: {name}]" if name else "[контакт]"
    if msg_type == "contactsArrayMessage":
        return "[контакты]"
    if msg_type == "reactionMessage":
        return f"[реакция {body.get('text') or ''}]".replace(" ]", "]")
    if msg_type in ("pollCreationMessage", "pollCreationMessageV2", "pollCreationMessageV3"):
        name = (body.get("name") or "").strip()
        return f"[опрос: {name}]" if name else "[опрос]"
    if msg_type in (
        "protocolMessage",
        "senderKeyDistributionMessage",
        "messageContextInfo",
        "pollUpdateMessage",
        "keepInChatMessage",
        "unknown",
        "",
    ):
        return None
    return f"[{msg_type}]"


def history_item(raw, number):
    """The slim form of an allowed history message that goes to the queue."""
    key = raw.get("key") or {}
    message_id = str(key.get("id") or "")[:128]
    if not message_id:
        return None
    try:
        timestamp = int(raw.get("messageTimestamp"))
    except (TypeError, ValueError):
        return None
    text = history_text(raw.get("messageType"), raw.get("message") or {})
    if text is None:
        return None
    return {
        "id": message_id,
        "phone": number,
        "from_me": bool(key.get("fromMe")),
        "ts": timestamp,
        "text": text[:HISTORY_TEXT_MAX],
    }


def _history(session, event_data):
    from .models import AllowedPhone

    data = event_data.get("data")
    raws = [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []
    numbers = [peer_number(raw.get("key")) for raw in raws]
    wanted = {number for number in numbers if number}
    allowed = set()
    if wanted:
        allowed = set(
            AllowedPhone.objects.filter(session_id=session["id"], phone__in=wanted).values_list("phone", flat=True)
        )
    items = []
    denied = 0
    for raw, number in zip(raws, numbers):
        if number and number in allowed:
            item = history_item(raw, number)
            if item is not None:
                items.append(item)
        else:
            denied += 1
    _count(session["session"], "history", True, len(items))
    _count(session["session"], "history", False, denied)
    if session["filter_mode"] not in HISTORY_MODES or not items:
        return COUNTED
    _queue_history(session["id"], items)
    return QUEUED


# ---------------------------------------------------------------------- live


def _strip_big_media(event_data):
    """Drop an oversized inline base64 (the worker then downloads the media
    through Evolution). The event dict is changed in place."""
    data = event_data.get("data")
    message = data.get("message") if isinstance(data, dict) else None
    if isinstance(message, dict):
        body = message.get("base64")
        if isinstance(body, str) and len(body) > MAX_INLINE_BASE64:
            message.pop("base64", None)


def _session_row(instance):
    from .models import Session

    try:
        uuid.UUID(str(instance))
    except (TypeError, ValueError):
        return None
    return Session.objects.filter(session=instance).values("id", "session", "filter_mode").first()


def handle(event_data):
    """Decide on one webhook event and queue it if it may pass. Returns one of
    QUEUED / DROPPED / COUNTED / IGNORED. Raises only on an internal failure
    (database down): the view then answers 503 and Evolution retries."""
    from .models import AllowedPhone, Session

    if not isinstance(event_data, dict):
        return IGNORED
    event = event_data.get("event")
    if event == EVENT_CONNECTION:
        _queue_event(event_data)
        return QUEUED
    if event not in LIVE_EVENTS and event != EVENT_HISTORY:
        return IGNORED
    session = _session_row(event_data.get("instance"))
    if session is None:
        logger.warning("waweb gate: event for an unknown instance dropped")
        return DROPPED
    mode = session["filter_mode"]
    if mode == Session.FILTER_OFF:
        if event == EVENT_HISTORY:
            return IGNORED  # never handled by event_processor
        _queue_event(event_data)
        return QUEUED
    if event == EVENT_HISTORY:
        return _history(session, event_data)

    data = event_data.get("data")
    number = peer_number(data.get("key") if isinstance(data, dict) else None)
    allowed = bool(number) and AllowedPhone.objects.filter(session_id=session["id"], phone=number).exists()
    _count(session["session"], "live", allowed)
    if mode != Session.FILTER_ON:
        return COUNTED
    if not allowed:
        return DROPPED
    _strip_big_media(event_data)
    _queue_event(event_data)
    return QUEUED
