"""Notifications to a person about a lead with a flow (WaqFlow).

Channels, each only if set on the flow:
  - Bitrix: im.notify.system.add to flow.notify_bitrix_user_id, only the
    kinds listed in flow.notify_bitrix_kinds (empty = every kind);
  - Telegram (flow.notify_telegram): flow.notify_telegram_chat_id only. Empty
    = no Telegram (a notify_error "no chat"); the global alert chat is for
    technical alerts and never gets a flow notification.

The text may carry the customer's name, number and question: it is never
logged and never stored in WaqEvent. A failing channel is recorded as a
notify_error event (the exception type and HTTP status only, never its text:
a failed Bitrix call carries the request) and never breaks the caller. Runs on the waq
worker only (HTTP calls), never on the webhook path.
"""

import logging

from . import alerts
from .models import WaqEvent

logger = logging.getLogger("django")

KIND_FAILED = "failed"
KIND_UNDELIVERED = "undelivered"
KIND_QUESTION = "question"
KIND_UNCLEAR = "unclear"
KIND_DEAL_NOT_UPDATED = "deal_not_updated"
# Warmup dialogue (warmup.py).
KIND_BOOKED = "booked"  # a call was requested (form or slot button)
KIND_HUMAN = "human"  # the customer asked for a person in the chat
KIND_WARMUP = "warmup"  # no carousel, a misconfigured script, "No" after "Yes"...
KINDS = (
    KIND_FAILED,
    KIND_UNDELIVERED,
    KIND_QUESTION,
    KIND_UNCLEAR,
    KIND_DEAL_NOT_UPDATED,
    KIND_BOOKED,
    KIND_HUMAN,
    KIND_WARMUP,
)


def kind_list(value):
    """The kinds of a notify_bitrix_kinds value (comma-separated, case and
    spaces ignored)."""
    return [part.strip().lower() for part in str(value or "").split(",") if part.strip()]


def unknown_kinds(value):
    return [kind for kind in kind_list(value) if kind not in KINDS]


def bitrix_gets(flow, kind):
    """The flow's Bitrix recipient gets this kind: notify_bitrix_kinds is
    empty (every kind) or lists it."""
    kinds = kind_list(getattr(flow, "notify_bitrix_kinds", ""))
    return not kinds or kind in kinds

QUESTION_MAX = 1000


def deal_url(cfg, lead):
    """Link to the deal on the portal of the sender's open line - the portal
    every other waq call to Bitrix goes to. '' if it is not known."""
    try:
        line = cfg.phone.line if cfg is not None and cfg.phone is not None else None
        portal = line.portal if line is not None else None
        if portal is None or not portal.domain:
            return ""
        return f"{portal.protocol or 'https'}://{portal.domain}/crm/deal/details/{lead.deal_id}/"
    except Exception as exc:
        logger.error("waq: deal link unavailable for deal %s: %s", lead.deal_id, type(exc).__name__)
        return ""


def question_text(lead, question):
    """The customer's question as the notification body (cut to 1000 chars)."""
    question = (question or "").strip()[:QUESTION_MAX]
    who = " · ".join(part for part in ((lead.name or "").strip(), lead.phone) if part)
    return "\n".join(["AI: ВОПРОС КЛИЕНТА · " + ((lead.project or "").strip() or "—"), who, question])


def notify(lead, kind, text):
    """Send `text` (plus the deal reference) through the channels of the
    lead's flow. Never raises. `kind`: for the error record, and Bitrix gets
    only the flow's notify_bitrix_kinds (Telegram gets every kind)."""
    try:
        flow = lead.flow if lead.flow_id else None
        if flow is None:
            return
        wants_bitrix = bool(flow.notify_bitrix_user_id) and bitrix_gets(flow, kind)
        wants_telegram = bool(flow.notify_telegram)
        if not (wants_bitrix or wants_telegram):
            return
        from .models import WaqSettings

        cfg = WaqSettings.objects.select_related("phone", "phone__line", "phone__line__portal").get(
            pk=WaqSettings.SINGLETON_PK
        )
        url = deal_url(cfg, lead)
        message = f"{text}\nСделка {lead.deal_id}" + (f": {url}" if url else "")
    except Exception as exc:
        _failed(lead, kind, "setup", alerts.error_brief(exc))
        return

    if wants_bitrix:
        try:
            from separator.bitrix.crest import call_method

            from . import tasks

            appinstance = tasks._app_instance(cfg)
            if appinstance is None:
                _failed(lead, kind, "bitrix", "no Bitrix app instance for the sender line")
            else:
                call_method(
                    appinstance,
                    "im.notify.system.add",
                    {"USER_ID": flow.notify_bitrix_user_id, "MESSAGE": message},
                )
        except Exception as exc:
            # crest.call_method puts the request (our message) into the
            # exception text: only its type and HTTP status are kept.
            _failed(lead, kind, "bitrix", alerts.error_brief(exc))

    if wants_telegram:
        chat_id = (flow.notify_telegram_chat_id or "").strip()
        if not chat_id:
            # Never the global alert chat: it is not meant for customer data.
            _failed(lead, kind, "telegram", "no chat")
            return
        try:
            if not alerts.send_to_chat(message, chat_id):
                _failed(lead, kind, "telegram", "telegram did not accept the notification")
        except Exception as exc:
            _failed(lead, kind, "telegram", alerts.error_brief(exc))


def _failed(lead, kind, channel, error):
    # `error` is a fixed reason or alerts.error_brief(): never an exception
    # text and never the notification text itself.
    logger.error("waq: %s notification (%s) failed for deal %s: %s", kind, channel, lead.deal_id, error)
    try:
        WaqEvent.objects.create(
            lead=lead,
            kind=WaqEvent.KIND_NOTIFY_ERROR,
            data={"deal_id": lead.deal_id, "kind": kind, "channel": channel, "error": error},
        )
    except Exception as record_exc:
        logger.error("waq: could not record a notify error: %s", type(record_exc).__name__)
