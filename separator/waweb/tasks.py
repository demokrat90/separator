import logging
import re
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
            resp = requests.post(url, json=payload, headers=headers)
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
            resp = requests.post(url, json=payload, headers=headers)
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
        requests.delete(url, headers=headers)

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
                    requests.delete(url, headers=headers)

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
        
        message = data.get('message', {})
        key_data = data.get('key', {})
        message_id = key_data.get('id')

        if redis_client.exists(f'waweb:{message_id}'):
            return "loop message"

        fromme = key_data.get('fromMe')
        sender = event_data.get('sender')
        if sender:
            sender = sender.split('@')[0]
        else:
            raise Exception({'sender not found'})
        if sender:
            sender = sender.split('@')[0]
        else:
            raise Exception({'sender not found'})
        
        # The customer's number was checked by the gate and handed over as
        # data["_peer"]; it is never worked out again here. Without it only a
        # group of a legacy ("off") session that does not ignore groups may
        # pass (the gate decided that too).
        remote_jid_raw = key_data.get('remoteJid')
        peer = data.get("_peer")
        if peer:
            remote_user = f"{peer}@s.whatsapp.net"
        elif session.filter_mode == Session.FILTER_OFF and isinstance(remote_jid_raw, str) and remote_jid_raw.endswith("@g.us"):
            remote_user = remote_jid_raw
        else:
            return "no checked peer"

        # Checked again before anything is fetched, and once more right
        # before delivery: the mode or the list may have changed meanwhile.
        refused = _delivery_refused(session.pk, peer)
        if refused:
            return refused

        pushName = data.get("pushName")
        if pushName:
            pushName = re.sub(r'[^\w\s\-\']', '', pushName).strip()

        group_message = False
        
        # если g.us значит группа
        if "g.us" in remote_user:
            participantPn = key_data.get('participantPn')
            participant = key_data.get('participant')
            group_message = True
            
            # Пытаемся найти номер телефона участника
            if participantPn and "@lid" not in participantPn:
                participant = participantPn
            
            # Если у нас все еще LID, пробуем разрешить его через API
            if participant and "@lid" in participant:
                try:
                    # Нормализуем искомый LID (убираем суффикс для сравнения)
                    target_lid = participant.split('@')[0]
                    
                    participants_data = requests.get(f"{server.url}/group/participants/{sessionid}", 
                                                params={"groupJid": remote_user}, headers=headers)
                    participants_data.raise_for_status()
                    participants_dict = participants_data.json()
                    participants_list = participants_dict.get('participants', [])
                    
                    # Ищем участника, сравнивая LID без суффиксов
                    found_participant = next((
                        p for p in participants_list 
                        if p.get('lid', '').split('@')[0] == target_lid
                    ), None)
                    
                    if found_participant:
                        participant = found_participant.get('id') # Берем JID (номер телефона)
                        
                except Exception as e:
                    logger.warning("waweb: group participant not resolved (%s)", type(e).__name__)
            
            participant = participant.split('@')[0] if participant else "Unknown"
            participant = f"{pushName} ({participant})" if pushName else participant
            
            params = {"groupJid": remote_user}
            group_name = requests.get(f"{server.url}/group/findGroupInfos/{sessionid}", params=params, headers=headers)
            if group_name.status_code == 200:
                pushName = group_name.json().get("subject")
        file_data = {}
        remote_user = remote_user.split('@')[0]

        profilepic_url = None
        if not group_message:
            profilepic = requests.post(f"{server.url}/chat/fetchProfilePictureUrl/{sessionid}", 
                                    json={"number": remote_user}, headers=headers)
            if profilepic.status_code == 200:
                profilepic = profilepic.json()
                profilepic_url = profilepic.get("profilePictureUrl")

        msg_type = data.get('messageType')
        fileName = None
        file_body = None
        text = None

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
            file_body, fileName = _media_from_event(message, media, message_id)
            if not file_body:
                file_body, fileName = _media_from_evolution(server, sessionid, headers, key_data, message)
            if file_body:
                file_data = {"fileName": fileName}
        
        # The last check before the attachment is saved and the message goes
        # to Bitrix (the media download above may have taken a while).
        refused = _delivery_refused(session.pk, peer)
        if refused:
            return refused

        try:
            
            # отправка сообщения в битрикс
            if session.line:
                line = session.line
                # Prepare file if present
                file_content_bytes = None
                if file_data:
                    import base64
                    file_content_bytes = base64.b64decode(file_body)

                if not text and not file_data and not fromme:
                    return "nothing to send"

                if group_message and text:
                    text = f"{participant}: {text}"
                attach = None
                
                if fromme:
                    file_url = None
                    if file_content_bytes:
                         file_url = bitrix_utils.save_temp_file(
                             file_content_bytes, fileName, session.app_instance
                         )
                    
                    source = data.get("source", "")
                    if source in (None, "unknown"):
                        source = ""
                    from_app = f"[B]{_('From WhatsApp')} {source}[/B][BR]"
                    
                    if file_url:
                        file_name = fileName[-fileName[::-1].find('.')-5:]
                        text = f"{from_app} [BR] {text}" if text else from_app
                        attach = [
                            {
                                "url": file_url,
                                "name": file_name,
                            }
                        ]
                    if text and not attach:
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
                    # Incoming message -> use temporary link for connector ingestion
                    download_url = None
                    if file_content_bytes:
                         download_url = bitrix_utils.save_temp_file(
                             file_content_bytes, fileName, session.app_instance
                         )

                    if download_url:
                        attach = [
                            {
                                "url": download_url,
                                "name": fileName
                            }
                        ]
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


def _media_from_event(message, media, message_id):
    """(base64, file name) of the media Evolution put into the event (webhook
    base64 on), else (None, None)."""
    body = message.get("base64") if isinstance(message, dict) else None
    if not isinstance(body, str) or not body:
        return None, None
    return body, _media_file_name(media, message_id)


def _media_file_name(media, message_id):
    import mimetypes

    name = (media.get("fileName") or "").strip() if isinstance(media, dict) else ""
    if name:
        return name
    mimetype = (media.get("mimetype") or "").split(";")[0].strip() if isinstance(media, dict) else ""
    extension = mimetypes.guess_extension(mimetype) or ""
    return f"{message_id}{extension}"


def _media_from_evolution(server, sessionid, headers, key_data, message):
    """Fallback: Evolution downloads the media. The whole message (key and
    content) is sent, so Evolution needs no stored copy of it (it keeps none:
    DATABASE_SAVE_DATA_NEW_MESSAGE=false). (base64, file name) or (None, None)."""
    try:
        clean = {k: v for k, v in (message or {}).items() if k != "base64"}
        response = requests.post(
            f"{server.url}/chat/getBase64FromMediaMessage/{sessionid}",
            json={"message": {"key": key_data, "message": clean}},
            headers=headers,
            timeout=60,
        )
        if response.status_code not in (200, 201):
            logger.warning("waweb: media download refused (HTTP %s)", response.status_code)
            return None, None
        answer = response.json()
        return answer.get("base64") or None, answer.get("fileName")
    except Exception as exc:
        logger.warning("waweb: media download failed (%s)", type(exc).__name__)
        return None, None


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
