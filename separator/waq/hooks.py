"""Entry points called from the WABA webhook flow (separator/waba/utils.py).

Hard rule: never break and never delay the path to Bitrix. Every function here
swallows its own exceptions, does only short database work and queues tasks
with 1 s broker timeouts and no publish retries. No HTTP call (Telegram, Graph,
Claude) is ever made from here: alerts are delivered by the waq worker.
"""

import json
import logging
import re
from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

logger = logging.getLogger("django")

REPLY_LOOKBACK_DAYS = 7
# Broker timeouts for the hook's own publish. The rest of the webhook path
# publishes with the global settings (5 s, with retries); the hook gets 1 s and
# no retries, so a sick Redis costs the Bitrix path at most a couple of seconds.
PUBLISH_TIMEOUT_SECONDS = 1


def publish(task, args):
    """Queue `task` with short broker timeouts and no publish retries."""
    app = task.app
    with app.connection_for_write(
        transport_options={
            "socket_timeout": PUBLISH_TIMEOUT_SECONDS,
            "socket_connect_timeout": PUBLISH_TIMEOUT_SECONDS,
            "retry_on_timeout": False,
            "max_retries": 0,
        }
    ) as connection:
        # The arguments may carry a customer's text or caption: keep them out of
        # the task-sent / task-received events (their args/kwargs reprs).
        task.apply_async(
            args=args, retry=False, connection=connection, argsrepr="(redacted)", kwargsrepr="{}"
        )


def queue_alert(text):
    """Alert from the webhook path: queued to the waq worker, never sent here
    (a slow Telegram must not hold worker-waba). Never raises."""
    try:
        from . import tasks

        publish(tasks.deliver_alert, [text])
        return True
    except Exception as exc:
        logger.error("waq: alert could not be queued (%s): %s", type(exc).__name__, text[:300])
        return False


def message_time(message):
    """Meta's unix `timestamp` of a message as an aware datetime, or None."""
    try:
        from datetime import datetime
        from datetime import timezone as dt_timezone

        return datetime.fromtimestamp(int(message.get("timestamp")), tz=dt_timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError, AttributeError):
        return None


def normalize_phone(value):
    """Meta `from` (digits) -> E.164 with '+'. None if there are no digits."""
    if not value:
        return None
    digits = re.sub(r"\D", "", str(value))
    return f"+{digits}" if digits else None


def slim_message(message):
    """What process_reply needs: id, type, the visible text and a button payload.

    A media message also carries its media id and caption (for the journal only;
    the classifier never reads them). Contacts and profile names are not passed on.
    """
    mtype = message.get("type")
    text = None
    payload = None
    if mtype == "text":
        text = (message.get("text") or {}).get("body")
    elif mtype == "button":
        button = message.get("button") or {}
        text = button.get("text")
        payload = button.get("payload")
    elif mtype == "interactive":
        interactive = message.get("interactive") or {}
        if interactive.get("type") == "nfm_reply":
            # A WhatsApp Flow answer (the warmup's booking form).
            return _slim_form(message, interactive.get("nfm_reply") or {})
        for key in ("button_reply", "list_reply"):
            reply = interactive.get(key) or {}
            if reply.get("title") or reply.get("id"):
                text = reply.get("title")
                payload = reply.get("id")
                break
    slim = {
        "id": message.get("id"),
        "type": mtype,
        "timestamp": message.get("timestamp"),
        "text": text,
        "payload": payload,
    }
    if mtype in ("image", "audio", "voice", "video", "document", "sticker"):
        media = message.get(mtype)
        if mtype == "voice" and not isinstance(media, dict):
            # Meta sends a voice note as `audio` (with voice: true); a `voice`
            # type is read from its own section first, then from `audio`.
            media = message.get("audio")
        if isinstance(media, dict):
            slim["media_id"] = media.get("id")
            slim["caption"] = media.get("caption")
    return slim


FORM_TEXT = "форма отправлена"  # journal / open line only, never sent to a customer


def _slim_form(message, reply):
    try:
        form = json.loads(reply.get("response_json") or "{}")
    except (TypeError, ValueError):
        form = {}
    return {
        "id": message.get("id"),
        "type": message.get("type"),
        "timestamp": message.get("timestamp"),
        "text": FORM_TEXT,
        "payload": "waq:form",
        "form": form if isinstance(form, dict) else {},
    }


def dialogue_for(customer, quoted_id=None):
    """The warmup dialogue an unmatched message of `customer` belongs to, or
    None: active / quiet, younger than its flow's warmup_dialogue_days, flow
    warmup on; the one whose message was quoted, else the latest. A plain
    indexed SELECT (no lock); the journal is read only to pick among several."""
    from .models import WaqDialogue, WaqMessage

    now = timezone.now()
    candidates = [
        dialogue
        for dialogue in WaqDialogue.objects.filter(phone=customer, state__in=WaqDialogue.ANSWERING_STATES)
        .select_related("flow")
        .order_by("-started_at")[:5]
        if dialogue.flow is not None
        and dialogue.flow.warmup_enabled
        and now - dialogue.started_at <= timedelta(days=dialogue.flow.warmup_dialogue_days)
    ]
    if not candidates:
        return None
    if quoted_id and len(candidates) > 1:
        lead_id = (
            WaqMessage.objects.filter(direction=WaqMessage.DIRECTION_OUT, wamid=quoted_id)
            .values_list("lead_id", flat=True)
            .first()
        )
        for dialogue in candidates:
            if lead_id and dialogue.lead_id == lead_id:
                return dialogue
    return candidates[0]


def _to_dialogue(customer, message, quoted_id, status):
    """No lead waits on this message: a warmup dialogue may (else `status`)."""
    dialogue = dialogue_for(customer, quoted_id)
    if dialogue is None:
        return status
    from . import tasks

    publish(tasks.process_dialogue, [dialogue.id, slim_message(message)])
    return "dialogue"


def context_id(message):
    """The wamid the customer answered (a button tap or a quoted reply), or None."""
    context = message.get("context")
    if not isinstance(context, dict):
        return None
    value = context.get("id")
    return str(value) if value else None


def handle_inbound_value(value, phone=None):
    """Queue process_reply for messages from numbers we are waiting on.

    A message that quotes one of our messages to this number (context.id = a
    lead's confirmation, reminder or clarify wamid) belongs to that lead only:
    it is queued for it if the lead still takes a reply, and for nobody
    otherwise - never moved to another lead of the same number. Any other
    message (no context, or a context we did not send) goes to the latest
    lead waiting on the number, as before.

    `phone` is the business waba.Phone the webhook arrived on (may be None).
    Returns a list of short statuses for the log; never raises.
    """
    try:
        messages = value.get("messages") or []
        if not messages:
            return []
        from .models import WaqLead, WaqSettings

        cfg = WaqSettings.objects.filter(pk=WaqSettings.SINGLETON_PK).only("phone_id").first()
        if cfg and cfg.phone_id and phone is not None and phone.id != cfg.phone_id:
            # A reply to another business number: the bot could not answer from
            # our sender anyway (no open window there).
            return ["other sender"]

        from . import tasks

        since = timezone.now() - timedelta(days=REPLY_LOOKBACK_DAYS)
        handled = []
        for message in messages:
            try:
                customer = normalize_phone(message.get("from"))
                if not customer or not message.get("id"):
                    handled.append("no phone or id")
                    continue
                # A template was attempted within the window and the dialogue is
                # not closed (see WaqLead.awaiting_reply_q). A plain SELECT: the
                # hook never waits on the row lock the gate holds during a POST.
                sent_at = message_time(message)
                # Also a lead the scheduler marked no_answer AFTER this message
                # was sent (a late webhook delivery).
                late_but_in_time = (
                    Q(state=WaqLead.STATE_NO_ANSWER, no_answer_at__gt=sent_at) if sent_at else Q(pk__in=[])
                )
                accepting = WaqLead.objects.filter(
                    WaqLead.awaiting_reply_q() | late_but_in_time,
                    Q(confirmation_attempted_at__gte=since)
                    | Q(reminder_attempted_at__gte=since)
                    | Q(confirmation_sent_at__gte=since),
                    phone=customer,
                )
                quoted_id = context_id(message)
                if quoted_id:
                    # The lead whose message was answered, whatever its state
                    # (by the phone index: few rows per number).
                    quoted = (
                        WaqLead.objects.filter(phone=customer)
                        .filter(
                            Q(confirmation_wamid=quoted_id)
                            | Q(reminder_wamid=quoted_id)
                            | Q(clarify_wamid=quoted_id)
                        )
                        .only("id")
                        .first()
                    )
                    if quoted is not None:
                        if not accepting.filter(pk=quoted.id).exists():
                            # Closed (or out of the window): nobody's reply -
                            # unless its warmup dialogue is still running.
                            handled.append(_to_dialogue(customer, message, quoted_id, "quoted lead closed"))
                            continue
                        publish(tasks.process_reply, [quoted.id, slim_message(message)])
                        handled.append("queued")
                        continue
                lead = (
                    accepting.order_by(
                        F("confirmation_attempted_at").desc(nulls_last=True),
                        F("confirmation_sent_at").desc(nulls_last=True),
                    )
                    .only("id")
                    .first()
                )
                if lead is None:
                    # A lead waiting on a template (a new request of the same
                    # number) always wins; only then a warmup dialogue.
                    handled.append(_to_dialogue(customer, message, quoted_id, "not ours"))
                    continue
                publish(tasks.process_reply, [lead.id, slim_message(message)])
                handled.append("queued")
            except Exception as exc:
                logger.error("waq: inbound message hook failed: %s", exc)
                handled.append("error")
        return handled
    except Exception as exc:
        logger.error("waq: handle_inbound_value failed: %s", exc)
        return ["error"]


DELIVERY_STATUSES = ("sent", "delivered", "read", "failed")

# A status whose wamid is not known (yet) is parked in the shared cache for a
# while: Meta may report a confirmation before the gate has committed its
# wamid; the gate replays it right after the commit (replay_parked_status).
# Only the most senior status is kept; failed is below delivered, as in
# tasks.process_status (a failure after a delivery is not trusted).
STATUS_PARK_SECONDS = 120
STATUS_PARK_RANK = {"sent": 1, "failed": 2, "delivered": 3, "read": 4}


def park_key(wamid):
    return f"waq:st:{wamid}"


def _park_status(item):
    """Keep the slimmed status in the cache unless a senior one is there.
    Never raises (a cache error only loses the replay)."""
    try:
        from django.core.cache import cache

        slim = slim_status(item)
        key = park_key(slim["id"])
        parked = cache.get(key)
        if isinstance(parked, dict) and STATUS_PARK_RANK.get(parked.get("status"), 0) >= STATUS_PARK_RANK.get(
            slim["status"], 0
        ):
            return False
        cache.set(key, slim, STATUS_PARK_SECONDS)
        return True
    except Exception as exc:
        logger.error("waq: status could not be parked: %s", type(exc).__name__)
        return False


def replay_parked_status(lead_id, wamid):
    """Called by the gate right after it committed confirmation_wamid: a
    status parked for that wamid is queued for the lead now. Never raises."""
    try:
        from django.core.cache import cache

        key = park_key(wamid)
        parked = cache.get(key)
        if not isinstance(parked, dict):
            return False
        from . import tasks

        publish(tasks.process_status, [lead_id, parked])
        cache.delete(key)
        return True
    except Exception as exc:
        logger.error("waq: parked status could not be replayed: %s", type(exc).__name__)
        return False


def slim_status(item):
    """What process_status needs: wamid, status, Meta time and the first error.

    The recipient's number, the conversation and pricing are not passed on.
    """
    errors = item.get("errors") or []
    first = errors[0] if errors and isinstance(errors[0], dict) else {}
    title = first.get("title") or first.get("message")
    return {
        "id": item.get("id"),
        "status": item.get("status"),
        "timestamp": item.get("timestamp"),
        "error_code": first.get("code"),
        "error_title": str(title)[:255] if title else None,
    }


def handle_status_value(value, phone=None):
    """Queue process_status for Meta's statuses of our confirmation templates.

    Matched by WaqLead.confirmation_wamid only: statuses of any other message
    (bot replies, operators' messages, other numbers) are not queued - they are
    parked in the cache for STATUS_PARK_SECONDS in case the wamid is one the
    gate has not committed yet. One indexed SELECT per webhook, no lock, no
    HTTP. Returns short statuses; never raises.
    """
    try:
        items = [
            item
            for item in (value.get("statuses") or [])
            if isinstance(item, dict) and item.get("id") and item.get("status") in DELIVERY_STATUSES
        ]
        if not items:
            return []
        from .models import WaqLead

        wamids = {str(item["id"]) for item in items}
        leads = dict(
            WaqLead.objects.filter(confirmation_wamid__in=wamids).values_list("confirmation_wamid", "id")
        )
        from . import tasks

        handled = []
        for item in items:
            try:
                lead_id = leads.get(str(item["id"]))
                if lead_id is None:
                    _park_status(item)
                    handled.append("not ours")
                    continue
                publish(tasks.process_status, [lead_id, slim_status(item)])
                handled.append("queued")
            except Exception as exc:
                logger.error("waq: status hook failed: %s", exc)
                handled.append("error")
        return handled
    except Exception as exc:
        logger.error("waq: handle_status_value failed: %s", exc)
        return ["error"]


def handle_quality_update(value):
    """phone_number_quality_update webhook: record + queue an alert. Never raises."""
    try:
        from .models import WaqEvent

        data = value if isinstance(value, dict) else {"raw": str(value)}
        WaqEvent.objects.create(kind=WaqEvent.KIND_QUALITY, data=data)
        parts = [f"{key}={data.get(key)}" for key in sorted(data) if data.get(key) not in (None, "")]
        queue_alert("phone quality update: " + ", ".join(parts))
        return True
    except Exception as exc:
        logger.error("waq: quality update hook failed: %s", exc)
        return False


def waq_template_names():
    from .models import WaqSettings

    cfg = WaqSettings.load()
    return {name.strip() for name in (cfg.template_confirmation, cfg.template_reminder) if name}


def handle_template_status(value):
    """message_template_status_update for one of our templates (any status other
    than APPROVED / PENDING_DELETION): record + queue an alert.

    Returns True if the event was ours and recorded, False otherwise.
    """
    try:
        name = (value or {}).get("message_template_name")
        if not name or name not in waq_template_names():
            return False
        from .models import WaqEvent

        WaqEvent.objects.create(kind=WaqEvent.KIND_TEMPLATE_STATUS, data=value)
        queue_alert(
            f"template {name} ({value.get('message_template_language')}): "
            f"{value.get('event')} reason={value.get('reason')}"
        )
        return True
    except Exception as exc:
        logger.error("waq: template status hook failed: %s", exc)
        return False


# Commands to the connector, not messages to the customer (separator/bitrix/utils.py).
OPERATOR_COMMANDS = ("#wa_block", "#wa_unblock")
BLOCK_COMMAND = "#wa_block"
# The latest operator messages of a number, for a dialogue that is created
# after them (warmup.start checks it before the carousel).
OPERATOR_SEEN_SECONDS = 15 * 60
OPERATOR_SEEN_KEEP = 10


def operator_seen_key(phone):
    return f"waq:op:{phone}"


def _remember_operator(customer, user, now):
    """[(iso time, user id)] of the number's latest operator messages in the
    shared cache. A cache error only loses the check. Never raises."""
    try:
        from django.core.cache import cache

        key = operator_seen_key(customer)
        seen = cache.get(key)
        seen = seen if isinstance(seen, list) else []
        seen = ([[now.isoformat(), user]] + seen)[:OPERATOR_SEEN_KEEP]
        cache.set(key, seen, OPERATOR_SEEN_SECONDS)
    except Exception as exc:
        logger.error("waq: operator message not remembered: %s", type(exc).__name__)


def operator_messages_since(phone, since, ignore_ids=()):
    """True if a Bitrix user (not in ignore_ids) wrote to the number after
    `since`, by the cache of the operator hook. Never raises."""
    try:
        from datetime import datetime

        from django.core.cache import cache

        for when, user in cache.get(operator_seen_key(phone)) or []:
            if user and user not in ignore_ids and datetime.fromisoformat(when) > since:
                return True
    except Exception as exc:
        logger.error("waq: operator messages not read: %s", type(exc).__name__)
    return False


def _real_user(bitrix_user_id):
    """The Bitrix user id as text, or '' for none / 0 (the line's own
    automatic messages: greeting, rating request...)."""
    user = "" if bitrix_user_id in (None, "") else str(bitrix_user_id).strip()
    return "" if user in ("0", "") else user


def handle_operator_message(chat, bitrix_user_id=None, has_content=True, command=""):
    """A Bitrix user wrote to the customer in the open line (ONIMCONNECTORMESSAGEADD,
    waba connector).

    - a message of a person (a user id that is not empty, not 0 and not in the
      flow's warmup_operator_ignore_ids) ends the number's answering warmup
      dialogues (state operator) and is remembered for 15 minutes in the cache
      (a dialogue created right after it must not start: warmup.start);
    - #wa_block stops them (state stopped: the number is blocked), nothing is
      sent to the customer; #wa_unblock changes nothing;
    - empty messages and messages without a user (the line's automatic
      greeting, a rating request) are not a takeover.
    The bot's own lines in the open line go through imconnector.send.messages
    (as the customer's side of the chat) and never arrive here.

    One SELECT of the number's answering dialogues; the rows are taken with
    SKIP LOCKED, so the hook never waits on a dialogue whose message is being
    sent - those are handed to the waq worker. No HTTP; never raises.
    """
    try:
        command = (command or "").strip().lower()
        customer = normalize_phone(chat)
        if not customer:
            return "no phone"
        user = _real_user(bitrix_user_id)
        if command == BLOCK_COMMAND:
            state, reason = "stopped", "blocked"
        elif command in OPERATOR_COMMANDS or not has_content:
            return "not a takeover"
        elif not user:
            return "no user"
        else:
            state, reason = "operator", "operator"
        from django.db import transaction

        from .models import WaqDialogue, WaqEvent

        now = timezone.now()
        if state == "operator":
            _remember_operator(customer, user, now)
        with transaction.atomic():
            rows = list(
                WaqDialogue.objects.filter(phone=customer, state__in=WaqDialogue.ANSWERING_STATES)
                .select_related("flow")
                .order_by("-started_at")[:5]
            )
            if not rows:
                return "no dialogue"
            targets = [
                row
                for row in rows
                if state == "stopped" or row.flow is None or user not in row.flow.operator_ignore_ids()
            ]
            if not targets:
                return "ignored user"
            ids = [row.id for row in targets]
            free = list(
                WaqDialogue.objects.select_for_update(skip_locked=True)
                .filter(pk__in=ids, state__in=WaqDialogue.ANSWERING_STATES)
                .values_list("id", flat=True)
            )
            if free:
                stamp = {"operator_at": now} if state == "operator" else {"stopped_at": now}
                WaqDialogue.objects.filter(pk__in=free).update(state=state, **stamp)
                for row in targets:
                    if row.id in free:
                        WaqEvent.objects.create(
                            lead_id=row.lead_id,
                            kind=WaqEvent.KIND_OPERATOR,
                            data={"deal_id": row.deal_id, "bitrix_user_id": user, "state": state},
                        )
                        if state == "operator":
                            from . import trace

                            trace.emit_for(row.lead_id, row.flow, trace.operator_line(user))
        busy = [dialogue_id for dialogue_id in ids if dialogue_id not in free]
        if busy:
            from . import tasks

            publish(tasks.warmup_operator, [busy, state, user])
        return reason
    except Exception as exc:
        logger.error("waq: operator hook failed: %s", type(exc).__name__)
        return "error"
