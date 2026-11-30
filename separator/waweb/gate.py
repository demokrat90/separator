"""The chat filter at the Evolution webhook (EventsHandler.create).

A broker's personal WhatsApp is linked as a companion device: every chat of
the phone reaches the webhook. Only chats with customers whose deal belongs to
an allowed responsible (Session.allowed_responsible_ids, kept in AllowedPhone
by separator.waweb.whitelist) may go any further. Everything else is dropped
right here: it never reaches Celery / Redis, the database or the logs.

Rules:
- connection.update passes for a known session only, rebuilt from the
  checked fields (instance, event, state, wuid, statusReason): nothing else of
  the body reaches Redis.
- messages.upsert / send.message: the chat type is judged on the ORIGINAL
  remoteJid: groups, statuses, broadcasts and newsletters are dropped; a
  one-to-one chat gives the customer's number from remoteJid, or from
  remoteJidAlt only when remoteJid is a LID (a bare LID without a phone is
  dropped). The number checked here is handed to the worker as data["_peer"];
  the worker never works it out again.
- The allowed numbers are compared in memory (whitelist.allowed_map): a
  customer number never goes into an SQL query here. A list older than
  WAWEB_WHITELIST_MAX_AGE counts as empty.
- messages.set (the history WhatsApp sends on linking): filtered message by
  message; only allowed ones are queued, slimmed to what the deal comment needs.
  This happens in "on" AND in "dry_run": the history comes only once, when the
  phone is linked, so it is kept from a dry run too (the deal comments are
  written only once the session is "on", see history.sync).
- Session.filter_mode: "on" queues allowed chats; "dry_run" queues no live
  message (only the counters move) but keeps the allowed history; "off" is the
  old behaviour for legacy sessions (not used for a broker's personal phone):
  one-to-one chats, plus groups if the session's groups_ignore is off; never
  statuses, broadcasts or newsletters; never the history.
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


CHAT_DIRECT = "direct"
CHAT_GROUP = "group"
CHAT_OTHER = "other"  # status, broadcast, newsletter, junk


def chat_kind(key):
    """The type of chat from the ORIGINAL remoteJid (before any substitution)."""
    jid = key.get("remoteJid") if isinstance(key, dict) else None
    if not isinstance(jid, str) or "@" not in jid:
        return CHAT_OTHER
    server = jid.rsplit("@", 1)[1]
    if server == "g.us":
        return CHAT_GROUP
    if server in PHONE_SERVERS or server == "lid":
        return CHAT_DIRECT
    return CHAT_OTHER  # broadcast (status@broadcast too), newsletter, ...


def _phone_of(jid):
    if not isinstance(jid, str):
        return None
    user, _, server = jid.partition("@")
    if server not in PHONE_SERVERS:
        return None
    user = user.split(":", 1)[0]
    return user if PHONE_RE.fullmatch(user) else None


def peer_number(key):
    """The customer's number of a one-to-one chat from a message key, or None
    (group, status, broadcast, newsletter, LID without a phone, junk).

    remoteJid if it is a phone JID; remoteJidAlt only when remoteJid is a LID
    (the same person's phone JID). Evolution 2.3.8 already puts the phone into
    remoteJid of messages.upsert when it knows it."""
    if chat_kind(key) != CHAT_DIRECT:
        return None
    jid = key.get("remoteJid")
    if jid.endswith("@lid"):
        return _phone_of(key.get("remoteJidAlt"))
    return _phone_of(jid)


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
    message_id = no_nul(message_id)
    if not message_id:
        return None
    return {
        "id": message_id,
        "phone": number,
        "from_me": bool(key.get("fromMe")),
        "ts": timestamp,
        "text": no_nul(text)[:HISTORY_TEXT_MAX],
    }


def no_nul(value):
    """Postgres text cannot hold NUL: it is removed, the rest is kept."""
    return str(value or "").replace("\x00", "")


def _history(session, event_data, allowed):
    data = event_data.get("data")
    raws = data if isinstance(data, list) else []
    items = []
    denied = 0
    for raw in raws:
        # One by one: a broken message is skipped, never the whole batch.
        try:
            number = peer_number(raw.get("key")) if isinstance(raw, dict) else None
            if number and number in allowed:
                item = history_item(raw, number)
                if item is not None:
                    items.append(item)
                continue
        except Exception as exc:
            logger.warning("waweb gate: a history message skipped (%s)", type(exc).__name__)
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
    return (
        Session.objects.filter(session=instance)
        .values("id", "session", "filter_mode", "groups_ignore", "allowed_version", "allowed_refreshed_at")
        .first()
    )


def _allowed(session):
    from .whitelist import allowed_map

    return allowed_map(session["id"], session["allowed_version"], session["allowed_refreshed_at"])


STATE_RE = re.compile(r"[a-z]{1,20}")
WUID_RE = re.compile(r"\d{7,15}@s\.whatsapp\.net")


def _connection_event(session, event_data):
    """connection.update rebuilt from the checked fields only."""
    data = event_data.get("data") if isinstance(event_data.get("data"), dict) else {}
    state = data.get("state")
    if not isinstance(state, str) or not STATE_RE.fullmatch(state):
        return None
    slim = {"state": state}
    wuid = data.get("wuid")
    if isinstance(wuid, str) and WUID_RE.fullmatch(wuid):
        slim["wuid"] = wuid
    reason = data.get("statusReason")
    if isinstance(reason, int) and not isinstance(reason, bool):
        slim["statusReason"] = reason
    return {"event": EVENT_CONNECTION, "instance": str(session["session"]), "data": slim}


def handle(event_data):
    """Decide on one webhook event and queue it if it may pass. Returns one of
    QUEUED / DROPPED / COUNTED / IGNORED. Raises only on an internal failure
    (database down): the view then answers 503 and Evolution retries."""
    from .models import Session

    if not isinstance(event_data, dict):
        return IGNORED
    event = event_data.get("event")
    if event != EVENT_CONNECTION and event not in LIVE_EVENTS and event != EVENT_HISTORY:
        return IGNORED
    session = _session_row(event_data.get("instance"))
    if session is None:
        logger.warning("waweb gate: event for an unknown instance dropped")
        return DROPPED
    if event == EVENT_CONNECTION:
        slim = _connection_event(session, event_data)
        if slim is None:
            return DROPPED
        _queue_event(slim)
        return QUEUED

    mode = session["filter_mode"]
    data = event_data.get("data")
    if event == EVENT_HISTORY:
        if mode == Session.FILTER_OFF:
            return IGNORED  # never handled by event_processor
        return _history(session, event_data, _allowed(session))

    if not isinstance(data, dict):
        return DROPPED
    key = data.get("key")
    kind = chat_kind(key)
    number = peer_number(key)
    if mode == Session.FILTER_OFF:
        # Legacy sessions only: the old behaviour, minus statuses / broadcasts
        # / newsletters, and groups only when the session does not ignore them.
        if kind == CHAT_GROUP and not session["groups_ignore"]:
            data.pop("_peer", None)
        elif number:
            data["_peer"] = number
        else:
            return DROPPED
        event_data.pop("apikey", None)
        _queue_event(event_data)
        return QUEUED

    allowed = bool(number) and number in _allowed(session)
    _count(session["session"], "live", allowed)
    if mode != Session.FILTER_ON:
        return COUNTED
    if not allowed:
        return DROPPED
    data["_peer"] = number
    event_data.pop("apikey", None)
    _strip_big_media(event_data)
    _queue_event(event_data)
    return QUEUED
