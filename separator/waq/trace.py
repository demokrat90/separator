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

from django.db import transaction
from django.utils import timezone

from . import alerts, flows

logger = logging.getLogger("django")

# Reasons in Russian (gate refusals and the site's wa_reason), in one place.
# A code that is not here is shown as it is.
REASONS = {
    "manual_stop": "поток выключен",
    "test_only": "номер не в тестовом списке",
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

RECEIVED_BLOCKED = "waq: заявка не принята ботом"
TEMPLATE_SENT = "waq: шаблон отправлен"
TEMPLATE_NOT_SENT = "waq: шаблон не отправлен"
SEND_DEFERRED = "waq: отправка отложена"
SEND_ERROR = "ошибка отправки"
SEND_UNCONFIRMED = "waq: отправка не подтверждена"


def reason_text(code):
    return REASONS.get(code, code)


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
            text = line(TEMPLATE_SENT, project)
        elif result.status == "failed":
            text = line(TEMPLATE_NOT_SENT, SEND_ERROR) if result.definite else SEND_UNCONFIRMED
        elif result.status == "cap":
            text = line(SEND_DEFERRED, reason_text(result.status))
        else:
            text = line(TEMPLATE_NOT_SENT, reason_text(result.status))
        emit(lead, text)
    except Exception as exc:
        logger.error("waq: trace line not prepared: %s", alerts.error_brief(exc))
