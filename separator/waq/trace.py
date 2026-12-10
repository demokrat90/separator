"""Trace lines: one Telegram line per bot action on a lead of a flow, while the
flow's trace_until is in the future (a safety net for the first days).

A line goes out only if the lead has a flow, flow.trace_until is set and not
over, flow.notify_telegram is on and flow.notify_telegram_chat_id is not empty.
Telegram only, never Bitrix, never the global alert chat. The line carries the
reason or the step, never the customer's name or number.

The send is its own Celery task (tasks.deliver_trace), queued through
hooks.publish (1 s broker timeouts, no retries) after the surrounding
transaction commits - never under a row lock, never before the template POST.
Nothing here raises: a broken broker or Telegram changes neither the answer to
the site nor the result of the gate.
"""

import logging
import re

from django.db import transaction
from django.utils import timezone

from . import alerts, flows

logger = logging.getLogger("django")

# Reasons in Russian (gate refusals and the site's wa_reason), in one place.
# A code that is not here is shown as it is.
REASONS = {
    "manual_stop": "поток выключен",
    "test_only": "номер не в тестовом списке",
    "channel_not_whatsapp": "клиент выбрал не WhatsApp",
    "stale": "заявка старше 30 минут",
    "stoplist": "номер в стоп-листе",
    "contacted_30d": "этому номеру уже писали за 30 дней",
    "cap": "лимит отправок",
    "autostop": "автостоп",
    "misconfigured": "ошибка настроек",
    "invalid_phone": "неверный номер",
    "not_mobile": "не мобильный номер",
    "no_behavior": "нет поведения на сайте",
    "spam_neighbour": "похоже на спам",
    "duplicate_1h": "повтор за час",
}

RECEIVED_BLOCKED = "заявка не принята ботом"
TEMPLATE_SENT = "шаблон отправлен"
TEMPLATE_NOT_SENT = "шаблон не отправлен"
SEND_DEFERRED = "отправка отложена"
SEND_ERROR = "ошибка отправки"
SEND_UNCONFIRMED = "отправка не подтверждена"


_CODE = re.compile(r"^[a-z0-9_]{1,40}$")
UNKNOWN_REASON = "неизвестная причина"


def reason_text(code):
    """Russian text for a reason code; the site may join several with commas.

    A value that is not a plain code (it comes from the request body) is never
    shown as is: it could carry anything, including customer data.
    """
    texts = []
    for part in str(code or "").split(","):
        part = part.strip()
        if not part:
            continue
        if part in REASONS:
            texts.append(REASONS[part])
        elif _CODE.match(part):
            texts.append(part)
        else:
            texts.append(UNKNOWN_REASON)
    return ", ".join(dict.fromkeys(texts))


def project_text(project):
    """The project name for a trace line, or "" if it does not look like one
    (no digits, no '@', at most 80 characters): the value comes from the
    request body and must not carry a name or a number into the chat."""
    project = (project or "").strip()
    if not project or len(project) > 80 or "@" in project or any(ch.isdigit() for ch in project):
        return ""
    return project


def line(*parts):
    """The parts that are not empty, joined with ' · '."""
    return " · ".join(part for part in parts if part)


def active(lead):
    """The lead's flow asks for trace lines right now."""
    flow = lead.flow if lead.flow_id else None
    if flow is None or flow.trace_until is None or timezone.now() >= flow.trace_until:
        return False
    return bool(flow.notify_telegram and (flow.notify_telegram_chat_id or "").strip())


def emit(lead, text):
    """Queue `text` as a trace line of `lead` after the commit. Never raises."""
    try:
        if not active(lead):
            return
        lead_id = lead.id
        transaction.on_commit(lambda: _queue(lead_id, text))
    except Exception as exc:
        logger.error("waq: trace line not scheduled: %s", alerts.error_brief(exc))


OPERATOR_TOOK_OVER = "оператор {user} написал клиенту — бот в этом диалоге замолчал"


def operator_line(user):
    return OPERATOR_TOOK_OVER.format(user=user or "—")


def emit_for(lead_id, flow, text):
    """emit() for a lead known by id and its (already loaded) flow: no query.
    Never raises."""
    try:
        if flow is None or flow.trace_until is None or timezone.now() >= flow.trace_until:
            return
        if not (flow.notify_telegram and (flow.notify_telegram_chat_id or "").strip()):
            return
        transaction.on_commit(lambda: _queue(lead_id, text))
    except Exception as exc:
        logger.error("waq: trace line not scheduled: %s", alerts.error_brief(exc))


def _queue(lead_id, text):
    try:
        from . import hooks, tasks

        hooks.publish(tasks.deliver_trace, [lead_id, text])
    except Exception as exc:
        # The broker's error text may carry its address and password.
        logger.error("waq: trace line not queued: %s", alerts.error_brief(exc))


def received_blocked(lead, reason):
    emit(lead, line(RECEIVED_BLOCKED, reason_text(reason)))


def after_gate(lead_id, result):
    """The trace line for the outcome of a confirmation gate run."""
    try:
        from .models import WaqLead

        if result.status == "skipped":
            return
        lead = WaqLead.objects.select_related("flow").filter(pk=lead_id).first()
        if lead is None or not active(lead):
            return
        if result.status == "sent":
            project = (lead.project or "").strip()
            if not project:
                from .models import WaqSettings

                project = flows.effective(WaqSettings.load(), lead).project_fallback
            text = line(TEMPLATE_SENT, project_text(project))
        elif result.status == "failed":
            text = line(TEMPLATE_NOT_SENT, SEND_ERROR) if result.definite else SEND_UNCONFIRMED
        elif result.status == "cap":
            text = line(SEND_DEFERRED, reason_text(result.status))
        else:
            text = line(TEMPLATE_NOT_SENT, reason_text(result.status))
        emit(lead, text)
    except Exception as exc:
        logger.error("waq: trace line not prepared: %s", alerts.error_brief(exc))
