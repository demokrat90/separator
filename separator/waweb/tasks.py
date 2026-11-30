import json
import logging
import math
import os
import re
import time
import uuid
import redis
import requests
from django.utils import timezone
from django.db.models import Q
from datetime import timedelta
from celery import shared_task
from django.utils.translation import gettext as _
import separator.waweb.utils as utils
from separator.waweb.models import Session

from django.conf import settings
import separator.bitrix.utils as bitrix_utils
import separator.bitrix.tasks as bitrix_tasks
from django.db import InterfaceError, OperationalError

redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)
logger = logging.getLogger("django")

# The Telegram alert when the linked phone drops off (no customer data in it).
DISCONNECT_ALERT = "WhatsApp Артёма отвязался от CRM, нужен новый QR"
# States after which the device has to be linked again (Evolution 2.3.8 sends
# "close" only when it does not reconnect by itself, "refused" when the QR
# limit is reached); "connecting" is a normal reconnect.
UNLINKED_STATES = ("close", "refused")
# Not "open" for this long: alerted by run_schedule even without close/refused.
STALE_SECONDS = 15 * 60


class WawebEventError(Exception):
    """event_processor failed. The message never carries the event (customer
    text, numbers): only the event name and the exception type."""


def _alert_disconnect(session):
    """Telegram alert through the waq bot (WAQ_TG_TOKEN): the session's chat,
    else the waq alert chat. Never raises; True if Telegram accepted it."""
    try:
        from separator.waq import alerts

        chat_id = (session.alert_chat_id or "").strip()
        if chat_id:
            return alerts.send_to_chat(DISCONNECT_ALERT, chat_id)
        return alerts.send_alert(DISCONNECT_ALERT)
    except Exception as exc:
        logger.warning("waweb: disconnect alert failed (%s)", type(exc).__name__)
        return False


def _note_state(session, state, now=None):
    """Keep the state and its time; alert once per drop-off of a linked phone."""
    now = now or timezone.now()
    previous = session.status
    fields = []
    if previous != state:
        session.status = state
        session.status_changed_at = now
        fields += ["status", "status_changed_at"]
    if state == "open":
        if session.disconnect_alerted:
            session.disconnect_alerted = False
            fields.append("disconnect_alerted")
    elif state in UNLINKED_STATES and session.phone and not session.disconnect_alerted:
        if _alert_disconnect(session):
            session.disconnect_alerted = True
            fields.append("disconnect_alerted")
    if fields:
        session.save(update_fields=fields)


STATE_CHECK_TIMEOUT = 5
STATE_CHECK_FAILURES = 3
STATE_FAILURES_KEY = "waweb:state-check-failures:{pk}"


def _ask_state(session):
    """The instance state Evolution reports (GET /instance/connectionState/
    {instance}, answer {"instance": {"instanceName", "state"}} in 2.3.8), "gone"
    for a 404, or None if the check itself failed."""
    server = session.server
    try:
        response = requests.get(
            f"{server.url.rstrip('/')}/instance/connectionState/{session.session}",
            headers={"apikey": session.apikey or server.api_key},
            timeout=STATE_CHECK_TIMEOUT,
        )
        if response.status_code == 404:
            return "gone"
        if response.status_code != 200:
            return None
        state = ((response.json() or {}).get("instance") or {}).get("state")
        return state if isinstance(state, str) and state else None
    except Exception as exc:
        logger.warning("waweb: connection state not read (%s)", type(exc).__name__)
        return None


def check_connection_states(now=None):
    """Every linked session is asked directly, whatever its stored state: a
    lost webhook otherwise leaves it green without delivery (or red after it
    came back). "open" sets the status to open and ends the episode (the
    alert flag and the failure count are reset, as the "open" webhook does).
    A confirmed non-open state, or STATE_CHECK_FAILURES failed checks in a
    row, raises the disconnect alert once per episode. Returns the number of
    alerts."""
    from django.core.cache import cache

    now = now or timezone.now()
    alerted = 0
    linked = (
        Session.objects.filter(server__isnull=False)
        .exclude(phone__isnull=True)
        .exclude(phone="")
        .select_related("server")
    )
    for session in linked:
        key = STATE_FAILURES_KEY.format(pk=session.pk)
        state = _ask_state(session)
        if state == "open":
            cache.delete(key)
            fields = []
            if session.status != "open":
                session.status = "open"
                session.status_changed_at = now
                fields += ["status", "status_changed_at"]
            if session.disconnect_alerted:
                session.disconnect_alerted = False
                fields.append("disconnect_alerted")
            if fields:
                session.save(update_fields=fields)
            continue
        if state is None:
            failures = (cache.get(key) or 0) + 1
            cache.set(key, failures, 24 * 3600)
            if failures < STATE_CHECK_FAILURES:
                continue
        else:
            cache.delete(key)
            state = "close" if state == "gone" else state
            if session.status != state:
                session.status = state
                session.status_changed_at = now
                session.save(update_fields=["status", "status_changed_at"])
        if not session.disconnect_alerted and _alert_disconnect(session):
            session.disconnect_alerted = True
            session.save(update_fields=["disconnect_alerted"])
            alerted += 1
    return alerted


def check_stale_connections(now=None):
    """Alert for linked sessions that have not been open for STALE_SECONDS
    (stuck in "connecting", or a close the webhook missed)."""
    now = now or timezone.now()
    stale = Session.objects.filter(
        phone__isnull=False,
        disconnect_alerted=False,
        status_changed_at__lt=now - timedelta(seconds=STALE_SECONDS),
    ).exclude(status="open").exclude(phone="")
    alerted = 0
    for session in stale:
        if _alert_disconnect(session):
            session.disconnect_alerted = True
            session.save(update_fields=["disconnect_alerted"])
            alerted += 1
    return alerted

@shared_task(queue='waweb')
def send_message(session_id, recipient, content, cont_type="string", caption=None):
    try:
        session = Session.objects.get(session=session_id)
        if session.date_end and timezone.now() > session.date_end:
            return "subscription has expired"
        server = session.server
        headers = {"apikey": session.apikey or server.api_key}
        cleaned = re.sub(r'\D', '', recipient)
        if cont_type == "string":
            payload = {
                "number": cleaned,
                "text": content,
                "linkPreview": True,
            }
            url = f"{server.url}/message/sendText/{session_id}"
            resp = requests.post(url, json=payload, headers=headers, timeout=EVOLUTION_TIMEOUT)
        elif cont_type == "media":
            if "data" not in content:
                content = utils.download_file(content)
            
            url = f"{server.url}/message/sendMedia/{session_id}"
            mimetype = content.get("mimetype", "")
            base_type = mimetype.split('/')[0]
            mediatype = base_type if base_type in ["image"] else "document"
            payload = {
                "number": cleaned,
                "mediatype": mediatype,
                "mimetype": content.get("mimetype"),
                "media": content.get("data"),
                "fileName": content.get("filename"),
                "caption": caption or ""
            }
            resp = requests.post(url, json=payload, headers=headers, timeout=(5, 120))
        else:
            raise Exception("Unknown cont_type")

        if resp and resp.status_code == 201:
            utils.store_msg(resp)
            return resp
        else:
            raise Exception(f"Request failed: {resp.status_code}, {resp.text}")

    except Exception as e:
        raise


@shared_task(queue='waweb')
def delete_sessions(days):
    now = timezone.now()
    filters = Q((Q(phone__isnull=True) | Q(phone='')) & Q(date_end__lt=now))
    if days is not None:
        try:
            days_int = int(days)
            date_limit = now - timedelta(days=days_int)
            filters = filters | Q(date_end__lt=date_limit)
        except (TypeError, ValueError):
            pass

    sessions = Session.objects.filter(filters)
    for session in sessions:
        server = session.server
        headers = {"apikey": server.api_key}
        url = f"{server.url}/instance/delete/{session.session}"
        try:
            requests.delete(url, headers=headers, timeout=EVOLUTION_TIMEOUT)
        except requests.RequestException as exc:
            logger.warning("waweb: instance not deleted (%s)", type(exc).__name__)

@shared_task(queue='waweb', ignore_result=True)
def event_processor(event_data):
    """One webhook event that passed the gate (separator.waweb.gate). Queued
    with argsrepr="(redacted)"; nothing of the event is ever logged."""
    sessionid = event_data.get('instance')
    if not sessionid:
        raise Exception({'sessionId is required'})
    
    try:
        uuid_obj = uuid.UUID(sessionid)
    except ValueError:
        raise Exception({'Invalid UUID format for sessionId'})

    try:
        session = Session.objects.get(session=sessionid)
    except Session.DoesNotExist:
        raise Exception({f'Session with sessionId {sessionid} does not exist'})
    
    event = event_data.get("event")
    data = event_data.get("data", {})
    # The event's "apikey" is never taken over: the gate drops it, and the
    # server key (or the one set in the admin) is what Separator uses.

    server = session.server
    headers = {"apikey": session.apikey or server.api_key}
    
    if event == "connection.update":
        state = data.get('state')
        _note_state(session, state)

        if state == "open" and data.get("wuid"):
            wuid = data.get("wuid")
            number = wuid.split("@")[0]
            check_sessions = Session.objects.filter(phone=number).exclude(session=sessionid)
            for other_session in check_sessions:
                other_session.phone = None
                other_session.save(update_fields=['phone'])
                if other_session.server:
                    headers = {"apikey": other_session.server.api_key}
                    url = f"{other_session.server.url.rstrip('/')}/instance/delete/{other_session.session}"
                    try:
                        requests.delete(url, headers=headers, timeout=EVOLUTION_TIMEOUT)
                    except requests.RequestException as exc:
                        logger.warning("waweb: other instance not deleted (%s)", type(exc).__name__)

            if not session.date_end and "separator.tariff" in settings.INSTALLED_APPS:
                from separator.tariff.utils import get_trial
                session.date_end = get_trial(session.owner, "waweb")
            
            # create lead in the vendor's b24 (estvita's own funnel; off unless
            # WAWEB_VENDOR_LEAD is set)
            if (
                getattr(settings, "WAWEB_VENDOR_LEAD", False)
                and session.phone != number
                and session.owner is not None
                and not session.owner.integrator
            ):
                from separator.bitrix.tasks import prepare_lead
                prepare_lead.delay(session.owner.id, f'New WhatsApp Web: {number}')            
            
            session.phone = number
            session.save()

    elif event in ["messages.upsert", "send.message"]:
        if session.date_end and timezone.now() > session.date_end:
            return "subscription has expired"

        # The gate queued a minimal object (gate.live_event): the checked
        # number as data["_peer"], the key, and the message rebuilt from the
        # fields read below (no quoted message of another chat).
        message = data.get('message') or {}
        key_data = data.get('key') or {}
        message_id = key_data.get('id')

        if redis_client.exists(f'waweb:{message_id}'):
            return "loop message"

        fromme = key_data.get('fromMe')
        peer = data.get("_peer")
        if not peer:
            return "no checked peer"

        # Checked again before anything is fetched, and once more right
        # before delivery: the mode or the list may have changed meanwhile.
        refused = _delivery_refused(session.pk, peer)
        if refused:
            return refused

        remote_user = peer
        pushName = data.get("pushName")
        if isinstance(pushName, str):
            pushName = re.sub(r'[^\w\s\-\']', '', pushName).strip()
        else:
            pushName = None

        profilepic_url = _profile_picture(server, sessionid, headers, remote_user)

        msg_type = data.get('messageType')
        fileName = None
        file_body = None
        text = None
        media = {}

        if msg_type == 'conversation':
            text = message.get('conversation')

        elif msg_type == 'locationMessage':
            location = message.get(msg_type, {})
            latitude  = location.get('degreesLatitude')
            longitude  = location.get('degreesLongitude')
            description = f"{location.get('name')}: {location.get('address')}"
            body = f"Link: https://www.google.com/maps/place/{latitude},{longitude}"
            if "None" not in description:
                body = f"Address: {description} \n {body}"
            text = body

        elif msg_type == 'contactMessage':
            text = message.get(msg_type, {}).get("vcard")
        
        elif msg_type == 'interactiveResponseMessage':
            interactive = message.get(msg_type, {})
            body = interactive.get("body", {})
            text = body.get("text")
            response = interactive.get("nativeFlowResponseMessage", {})
            name = response.get("name", "")
            text = f"{name} {text}"

        elif msg_type == 'reactionMessage':
            reaction = message.get(msg_type, {})
            text = reaction.get("text")

        elif msg_type == 'ephemeralMessage':
            ephemeralMessage = message.get(msg_type, {})
            extendedTextMessage = (
                ephemeralMessage.get('message', {})
                .get('extendedTextMessage', {})
            )
            text = extendedTextMessage.get('text')

        elif msg_type == 'templateMessage':
            template = message.get(msg_type, {})
            content = title = footer = None
            hydrated = template.get('hydratedTemplate')
            if hydrated:
                title = hydrated.get("hydratedTitleText", "")
                content = hydrated.get("hydratedContentText", "")
                footer = hydrated.get("hydratedFooterText", "")
            interactive = template.get('interactiveMessageTemplate')
            if interactive:
                title = (interactive.get('header') or {}).get('title', title or '')
                content = (interactive.get('body') or {}).get('text', content or '')
            text = f"{(title or '').strip()} \n {(content or '').strip()} \n {(footer or '').strip()}"

        elif msg_type in ["imageMessage", "documentMessage", "videoMessage", "audioMessage"]:
            media = message.get(msg_type, {}) or {}
            text = media.get("caption")
            file_body, fileName, note = _fetch_media(
                server, sessionid, headers, key_data, message, msg_type, media, message_id
            )
            if note:
                text = f"{text}\n{note}" if text else note

        # The last check before the attachment is saved and the message goes
        # to Bitrix (the media download above may have taken a while).
        refused = _delivery_refused(session.pk, peer)
        if refused:
            return refused

        try:
            # отправка сообщения в битрикс
            if session.line:
                line = session.line
                file_content_bytes = None
                if file_body:
                    import base64
                    file_content_bytes = base64.b64decode(file_body)
                    if len(file_content_bytes) > _max_media_bytes():
                        # the actual size decides, whatever was announced
                        note = _too_large_note(len(file_content_bytes))
                        file_content_bytes = None
                        text = f"{text}\n{note}" if text else note

                if not text and not file_content_bytes and not fromme:
                    return "nothing to send"

                attach = None
                if file_content_bytes:
                    # A unique storage name per attachment (two customers'
                    # "passport.pdf" never share a file); the original name
                    # is only shown.
                    file_url = bitrix_utils.save_temp_file(
                        file_content_bytes, storage_name(fileName), session.app_instance
                    )
                    if file_url:
                        attach = [{"url": file_url, "name": display_name(fileName)}]
                    else:
                        note = _failed_note(msg_type, media)
                        text = f"{text}\n{note}" if text else note

                if fromme:
                    source = data.get("source", "")
                    if source in (None, "unknown"):
                        source = ""
                    from_app = f"[B]{_('From WhatsApp')} {source}[/B][BR]"
                    if attach:
                        text = f"{from_app} [BR] {text}" if text else from_app
                    elif text:
                        text = f"{from_app} {text}"
                    if text or attach:
                        bitrix_tasks.send_messages.delay(
                            session.app_instance.id,
                            remote_user,
                            text,
                            line.connector.code,
                            line.line_id,
                            attachments=attach,
                            manager_id=0,
                        )
                else:
                    bitrix_tasks.send_messages.delay(
                        session.app_instance.id,
                        remote_user,
                        text,
                        line.connector.code,
                        line.line_id,
                        pushName=pushName,
                        message_id=message_id,
                        attachments=attach,
                        profilepic_url=profilepic_url,
                    )

        except Exception as e:
            logger.error("waweb: %s not delivered to Bitrix (%s)", event, type(e).__name__)
            raise WawebEventError(f"{event}: {type(e).__name__}") from None


def _delivery_refused(session_pk, peer):
    """None if the message may go to Bitrix now, else the reason. Read fresh
    from the database every time: only filter mode "on" delivers (a session
    switched to dry_run or off after the gate let the message in delivers
    nothing), and only to a number in the current list."""
    from .whitelist import allowed_map

    row = (
        Session.objects.filter(pk=session_pk)
        .values("filter_mode", "allowed_version", "allowed_refreshed_at")
        .first()
    )
    if row is None:
        return "no session"
    if row["filter_mode"] != Session.FILTER_ON:
        return "filter not on"
    if not peer or peer not in allowed_map(session_pk, row["allowed_version"], row["allowed_refreshed_at"]):
        return "no longer allowed"
    return None


# Every request to Evolution on the waweb path has a timeout.
EVOLUTION_TIMEOUT = (5, 30)  # connect, read (seconds)
PROFILE_PICTURE_TIMEOUT = 5
MEDIA_TIMEOUT = (5, 60)
MEDIA_ATTEMPTS = 3
MEDIA_BACKOFF_SECONDS = (2, 5)
MEDIA_CHUNK = 64 * 1024

MEDIA_LABELS = {
    "imageMessage": "фото",
    "videoMessage": "видео",
    "documentMessage": "документ",
}


def _sleep(seconds):
    time.sleep(seconds)


def b64_size(text):
    """Bytes a base64 string decodes to (the "=" padding counted out)."""
    text = text.strip()
    padding = len(text) - len(text.rstrip("="))
    return len(text) * 3 // 4 - min(padding, 2)


def _max_media_bytes():
    return int(getattr(settings, "WAWEB_MAX_MEDIA_BYTES", 25 * 1024 * 1024))


def _failed_note(msg_type, media):
    if msg_type == "audioMessage":
        label = "голосовое" if isinstance(media, dict) and media.get("ptt") else "аудио"
    else:
        label = MEDIA_LABELS.get(msg_type, "вложение")
    verb = "не загрузился" if label == "документ" else "не загрузилось"
    return f"[{label} {verb}]"


def _too_large_note(size):
    if size:
        shown = f"{max(1, math.ceil(size / (1024 * 1024)))} МБ"
    else:
        shown = f"больше {_max_media_bytes() // (1024 * 1024)} МБ"
    return f"[вложение {shown} — не загружено, смотрите в WhatsApp]"


def file_length(media):
    """fileLength of a media message: an int, a numeric string, or a
    protobuf Long as {"low": .., "high": .., "unsigned": ..}. None if unknown."""
    value = media.get("fileLength") if isinstance(media, dict) else None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    if isinstance(value, dict):
        try:
            return (int(value.get("high") or 0) << 32) + (int(value.get("low") or 0) & 0xFFFFFFFF)
        except (TypeError, ValueError):
            return None
    return None


def storage_name(name):
    """A unique file name for the temporary store: a uuid and the original
    extension only (never a path, never shared by two attachments)."""
    extension = os.path.splitext(os.path.basename(str(name or "")))[1]
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,10}", extension or ""):
        extension = ""
    return f"waweb-{uuid.uuid4().hex}{extension}"


def display_name(name):
    shown = os.path.basename(str(name or "").replace("\\", "/")).replace("\x00", "").strip()
    return shown[:200] or "file"


def _profile_picture(server, sessionid, headers, number):
    """The avatar URL, or None: optional, a short timeout, never fatal."""
    try:
        response = requests.post(
            f"{server.url}/chat/fetchProfilePictureUrl/{sessionid}",
            json={"number": number},
            headers=headers,
            timeout=PROFILE_PICTURE_TIMEOUT,
        )
        if response.status_code == 200:
            return (response.json() or {}).get("profilePictureUrl")
    except Exception as exc:
        logger.warning("waweb: profile picture skipped (%s)", type(exc).__name__)
    return None


class _TooLarge(Exception):
    def __init__(self, size=None):
        super().__init__("media too large")
        self.size = size


def _fetch_media(server, sessionid, headers, key_data, message, msg_type, media, message_id):
    """(base64, file name, note). The note goes to Bitrix instead of a file
    that is too large or could not be downloaded; the message is never lost."""
    limit = _max_media_bytes()
    size = file_length(media)
    if size and size > limit:
        return None, None, _too_large_note(size)
    inline = message.get("base64") if isinstance(message, dict) else None
    if isinstance(inline, str) and inline:
        if b64_size(inline) > limit:
            return None, None, _too_large_note(b64_size(inline))
        return inline, _media_file_name(media, message_id), None
    for attempt in range(MEDIA_ATTEMPTS):
        try:
            body, name = _download_media(server, sessionid, headers, key_data, message, limit)
        except _TooLarge as too_large:
            return None, None, _too_large_note(too_large.size)
        if body:
            return body, name or _media_file_name(media, message_id), None
        if attempt < MEDIA_ATTEMPTS - 1:
            _sleep(MEDIA_BACKOFF_SECONDS[min(attempt, len(MEDIA_BACKOFF_SECONDS) - 1)])
    return None, None, _failed_note(msg_type, media)


def _media_file_name(media, message_id):
    import mimetypes

    name = media.get("fileName") if isinstance(media, dict) else None
    if isinstance(name, str) and name.strip():
        return name.strip()
    mimetype = media.get("mimetype") if isinstance(media, dict) else None
    mimetype = mimetype if isinstance(mimetype, str) else ""
    extension = mimetypes.guess_extension(mimetype.split(";")[0].strip()) or ""
    return f"{message_id}{extension}"


def _download_media(server, sessionid, headers, key_data, message, limit):
    """Evolution downloads the media. The whole message (key and content) is
    sent, so Evolution needs no stored copy of it (it keeps none:
    DATABASE_SAVE_DATA_NEW_MESSAGE=false). The answer is read as a stream and
    cut off past the size limit. (base64, file name) or (None, None); raises
    _TooLarge."""
    clean = {k: v for k, v in (message or {}).items() if k != "base64"}
    cap = limit * 4 // 3 + 64 * 1024  # base64 of the limit plus the JSON around it
    response = None
    try:
        response = requests.post(
            f"{server.url}/chat/getBase64FromMediaMessage/{sessionid}",
            json={"message": {"key": key_data, "message": clean}},
            headers=headers,
            timeout=MEDIA_TIMEOUT,
            stream=True,
        )
        if response.status_code not in (200, 201):
            logger.warning("waweb: media download refused (HTTP %s)", response.status_code)
            return None, None
        chunks, read = [], 0
        for chunk in response.iter_content(MEDIA_CHUNK):
            read += len(chunk)
            if read > cap:
                raise _TooLarge()
            chunks.append(chunk)
        answer = json.loads(b"".join(chunks) or b"{}")
        body = answer.get("base64") if isinstance(answer, dict) else None
        if not isinstance(body, str) or not body:
            return None, None
        if b64_size(body) > limit:
            raise _TooLarge(b64_size(body))
        name = answer.get("fileName")
        return body, name if isinstance(name, str) else None
    except _TooLarge:
        raise
    except Exception as exc:
        logger.warning("waweb: media download failed (%s)", type(exc).__name__)
        return None, None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass


@shared_task(
    queue='waweb',
    ignore_result=True,
    autoretry_for=(OperationalError, InterfaceError),
    retry_backoff=5,
    retry_backoff_max=300,
    retry_jitter=True,
    max_retries=8,
)
def store_history(session_pk, items):
    """Allowed history messages from the gate (slim, see gate.history_item).
    Queued with argsrepr="(redacted)". A database hiccup is retried with a
    backoff (the webhook was already answered 200); a retry is harmless:
    every message is stored by its unique key (get_or_create)."""
    from . import history

    created = history.store(session_pk, items)
    sync_history.apply_async(
        args=[session_pk], countdown=history.PAUSE_SECONDS + 5, argsrepr="(redacted)", kwargsrepr="{}"
    )
    return created


@shared_task(queue='waweb', ignore_result=True)
def sync_history(session_pk):
    """Write the history comments once the batches have stopped (each batch
    queues one of these; run_schedule picks up whatever is left)."""
    from . import history

    return history.sync(session_pk)


@shared_task(queue='waweb', ignore_result=True)
def run_schedule():
    """Every 5 minutes (beat): allowed numbers from Bitrix, pending history
    comments, alerts for phones that dropped off without a webhook."""
    from . import history, whitelist

    for session in Session.objects.exclude(filter_mode=Session.FILTER_OFF).select_related("app_instance", "line"):
        try:
            whitelist.refresh(session)
        except Exception as exc:
            logger.error("waweb: refresh failed for session %s (%s)", session.pk, type(exc).__name__)
        try:
            whitelist.alert_if_stale(session)
        except Exception as exc:
            logger.error("waweb: stale list check failed for session %s (%s)", session.pk, type(exc).__name__)
        if session.filter_mode == Session.FILTER_ON:
            history.sync(session.pk)
    try:
        check_connection_states()
    except Exception as exc:
        logger.error("waweb: connection state check failed (%s)", type(exc).__name__)
    try:
        check_stale_connections()
    except Exception as exc:
        logger.error("waweb: stale connection check failed (%s)", type(exc).__name__)


@shared_task(queue='waweb', ignore_result=True)
def refresh_allowed(session_pk):
    """Rebuild one session's list now (queued by Session.save() when the scope
    of the list changed)."""
    from . import whitelist

    session = Session.objects.filter(pk=session_pk).select_related("app_instance", "line").first()
    if session is None or session.filter_mode == Session.FILTER_OFF:
        return "skipped"
    return whitelist.refresh(session)
