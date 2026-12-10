"""Celery tasks: confirmation send, reminder / no-answer scheduler, reply handling.

All waq tasks run on their own queue `waq` (own worker): a slow Claude or Graph
call never holds the single slot that the Bitrix open-line traffic uses.

Send tasks run with acks_late=False (at most once); the gate additionally
records every attempt before the request and never repeats it.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import alerts, classify, flows, hooks, journal, localtime, notify, trace, transcript, warmup
from .gate import KIND_CONFIRMATION, KIND_REMINDER, gate, post_message, wamid_of
from .models import WaqEvent, WaqLead, WaqPhone, WaqSettings

logger = logging.getLogger("django")

QUEUE = "waq"
OPEN_LINE_DELAY_SECONDS = 20

AUTOSTOP_NEGATIVE_ABS = 3
AUTOSTOP_MIN_CONFIRMATIONS = 5
AUTOSTOP_NEGATIVE_SHARE = 0.30

# A flow lead whose confirmation has no "delivered" this long after the send
# gets one comment and one notification (checked by run_schedule).
UNDELIVERED_NOTICE_AFTER = timedelta(hours=2)
# A flow lead that answered but is still waiting (BOT, WHO / COMPANY, an
# unclear reply...) is closed this long after its latest inbound message (the
# WhatsApp customer service window is over by then).
REPLIED_CLOSE_AFTER = timedelta(hours=24)

# Delivery statuses (Meta `statuses` webhook) of the confirmation, in order.
# failed is final and is not taken after delivered / read.
STATUS_RANK = {"sent": 1, "delivered": 2, "read": 3}
STATUS_FAILED = "failed"

# What the deal timeline comment says for each class.
COMMENT_LABELS = {
    classify.QUAL: "подтвердил заявку",
    classify.QUAL_QUESTION: "задал вопрос по объекту",
    classify.BOT: "спросил, не бот ли",
}
MEDIA_LABEL = "медиа, не расшифровано"
NOT_LEAD_BUTTON_LABEL = "нажал кнопку «нет»"
NOT_LEAD_TEXT_LABEL = "по тексту ответа: не оставлял заявку / ошибся номером / спам / не по делу"
# Delivery of the confirmation (flow leads only).
FAILED_COMMENT = "AI: НЕ ДОСТАВЛЕНО"
UNDELIVERED_COMMENT = "AI: пока не доставлено · 2 ч после отправки"
LATE_DELIVERY_COMMENT = "AI: доставлено с опозданием"
SILENCE_COMMENTS = {
    "read": "AI: прочитано, ответа нет",
    "delivered": "AI: доставлено, ответа нет",
}
SILENCE_UNDELIVERED_COMMENT = "AI: не доставлено, ответа нет"
REPLIED_CLOSE_COMMENT = "AI: ответа по существу нет · диалог закрыт"
OUTCOME_COMMENTS = {
    classify.STOP: "AI: СТОП",
    classify.WHO: "AI: спросил „кто это“",
    classify.COMPANY: "AI: спросил „какая компания“",
}

# _send_reply() outcomes
REPLY_SENT = "sent"
REPLY_EMPTY = "empty"  # no text configured: nothing to send, by design
REPLY_MANUAL_STOP = "manual_stop"
REPLY_FAILED = "failed"
REPLY_CLOSED = "closed"  # another message closed the dialogue first
REPLY_NOTES = {
    REPLY_MANUAL_STOP: "ответ клиенту не отправлен: ручной стоп",
    REPLY_FAILED: "ответ клиенту не отправлен: ошибка отправки",
    REPLY_CLOSED: "ответ клиенту не отправлен: диалог уже закрыт",
}
CLOSING_STATES = (WaqLead.STATE_QUALIFIED, WaqLead.STATE_NOT_LEAD, WaqLead.STATE_STOPPED)

# A lead with a flow: a reply the bot did not understand (model UNSURE, media,
# sticker, location, ...) gets one clarifying question with the template's
# yes / no buttons; a second one goes to a person. The lead keeps waiting and
# the deal is not moved either way.
CLARIFY_COMMENT = "AI: не понял ответ · переспросил"
CLARIFY_AGAIN_COMMENT = "AI: повторно не понял · посмотреть вручную"
CLARIFY_OFF_COMMENT = "AI: не понял ответ · посмотреть вручную"
CLARIFY_NOT_SENT_COMMENT = "AI: не понял ответ · переспрос не отправлен"
CLARIFY_AGAIN_NOTICE = "AI: повторно не понял ответ"
CLARIFY_SENT = "sent"
CLARIFY_ALREADY = "already"  # asked before: never a second time
CLARIFY_NOT_TEST_PHONE = "not_test_phone"
CLARIFY_NOT_SENT_NOTES = {
    REPLY_MANUAL_STOP: "ручной стоп",
    REPLY_FAILED: "ошибка отправки",
    REPLY_CLOSED: "диалог уже закрыт",
    CLARIFY_NOT_TEST_PHONE: "номер не в списке тестовых",
}
# Interactive reply button title limit (Cloud API).
BUTTON_TITLE_MAX = 20
# Inbound types that are not an answer written by the customer: no clarify,
# ignored as before (a reaction; Meta's system notices such as a number change).
NOT_AN_ANSWER_TYPES = ("reaction", "system", "request_welcome")

# Qualification in a flow with a responsible: the deal's contact gets him too.
CONTACT_NOT_REASSIGNED = "контакт не переназначен"
# Qualification in a flow whose crm.deal.update failed: a person moves the deal.
DEAL_NOT_UPDATED = "стадия НЕ изменена: ошибка Битрикса"
DEAL_NOT_UPDATED_NOTICE = "AI: КВАЛ, но стадия не изменена"


# --------------------------------------------------------------------------- send


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def deliver_alert(text):
    """Telegram alert queued from the webhook path (hooks.queue_alert)."""
    return alerts.send_alert(text)


# Not the waq queue: a slow Telegram must never delay a template (worker-misc).
TRACE_QUEUE = "default"


@shared_task(queue=TRACE_QUEUE, acks_late=False, ignore_result=True)
def deliver_trace(lead_id, text):
    """One trace line (trace.py) to the flow's Telegram chat, with the deal link.

    Re-checks the flow's conditions at send time. Never raises: the text has no
    customer data, but a failed call is logged by type and HTTP status only.
    """
    try:
        lead = WaqLead.objects.select_related("flow").filter(pk=lead_id).first()
        if lead is None or not trace.active(lead):
            return False
        cfg = (
            WaqSettings.objects.select_related("phone", "phone__line", "phone__line__portal")
            .filter(pk=WaqSettings.SINGLETON_PK)
            .first()
        ) or WaqSettings.load()
        url = notify.deal_url(cfg, lead)
        message = f"{text}\nСделка {lead.deal_id}" + (f": {url}" if url else "")
        sent = alerts.send_to_chat(message, lead.flow.notify_telegram_chat_id.strip())
        if not sent:
            logger.warning("waq: trace line for deal %s was not accepted by Telegram", lead.deal_id)
        return bool(sent)
    except Exception as exc:
        logger.error("waq: trace line not sent for lead %s: %s", lead_id, alerts.error_brief(exc))
        return False


# Later attempts of a deal dialogue comment that Bitrix did not take (timeout,
# 5xx, the plan switched REST off): seconds before each retry.
TRANSCRIPT_RETRY_SECONDS = (120, 600, 1800)


@shared_task(bind=True, queue=QUEUE, acks_late=False, ignore_result=True, max_retries=len(TRANSCRIPT_RETRY_SECONDS))
def sync_transcript(self, lead_id, retry=True):
    """The deal's dialogue comment, rebuilt from the journal (transcript.py).
    Runs on the waq queue (one slot): syncs of one lead never overlap. The
    run_schedule sweep queues it with retry=False (it comes back itself)."""
    result = transcript.sync(lead_id)
    if (
        retry
        and result == transcript.RETRY
        and not self.request.called_directly
        and self.request.retries < self.max_retries
    ):
        raise self.retry(
            countdown=TRANSCRIPT_RETRY_SECONDS[self.request.retries], argsrepr="(redacted)", kwargsrepr="{}"
        )
    return result


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def send_confirmation(lead_id):
    result = gate(lead_id, KIND_CONFIRMATION)
    return result.status


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def run_schedule():
    """Every 5 minutes: mark no-answer leads, then send due reminders.

    Only leads that never answered at all (replied_at is empty) get a reminder
    or become no_answer. The local-hour window is checked here as a cheap
    filter and again by the gate, under its locks, right before sending.
    """
    cfg = WaqSettings.load()
    now = timezone.now()
    answer_deadline = now - timedelta(hours=cfg.no_answer_after_hours)

    # Counted from the first template attempt, so a confirmation with an
    # unknown outcome (timeout) also ends as no_answer.
    expired = WaqLead.objects.filter(
        WaqLead.awaiting_reply_q(),
        Q(confirmation_attempted_at__lte=answer_deadline) | Q(confirmation_sent_at__lte=answer_deadline),
        replied_at__isnull=True,
    ).update(state=WaqLead.STATE_NO_ANSWER, no_answer_at=now)
    if expired:
        _comment_silence(cfg, now)
    closed = _close_after_reply(cfg, now)
    _notice_undelivered(cfg, now)
    _resync_transcripts(now)
    _warmup_schedule(now)

    if not cfg.reminder_enabled:
        return {"no_answer": expired, "closed_after_reply": closed, "reminders": "disabled"}

    due = WaqLead.objects.filter(
        state=WaqLead.STATE_CONFIRMATION_SENT,
        replied_at__isnull=True,
        reminder_sent_at__isnull=True,
        reminder_attempted_at__isnull=True,
        confirmation_sent_at__lte=now - timedelta(minutes=cfg.reminder_after_min),
        confirmation_sent_at__gte=now - timedelta(minutes=cfg.reminder_before_min),
        confirmation_sent_at__gt=answer_deadline,
    ).order_by("confirmation_sent_at")

    outcomes = {}
    for lead in due:
        if not localtime.in_window(
            lead.phone, cfg.reminder_window_start, cfg.reminder_window_end, now, payload=lead.payload
        ):
            outcomes["outside_window"] = outcomes.get("outside_window", 0) + 1
            continue
        status = gate(lead.id, KIND_REMINDER).status
        outcomes[status] = outcomes.get(status, 0) + 1
    return {"no_answer": expired, "closed_after_reply": closed, **outcomes}


def _warmup_schedule(now):
    """Warmup dialogues: the nudge to the silent ones, closing the old ones
    (warmup.run_schedule). Never raises; the result is not part of ours."""
    try:
        from . import warmup

        warmup.run_schedule(now)
    except Exception as exc:
        logger.error("waq: warmup schedule failed: %s", alerts.error_brief(exc))


def _resync_transcripts(now):
    """Deal dialogue comments behind their journal (a sync never queued or out
    of retries): queued again, without retries. Never raises."""
    try:
        for lead_id in transcript.stale_lead_ids(now)[: transcript.MAX_RESYNC_PER_RUN]:
            if not transcript.queue(lead_id, retry=False):
                break  # the broker is sick: the next run tries again
    except Exception as exc:
        logger.error("waq: transcript resync failed: %s", alerts.error_brief(exc))


def _flow_lead_q():
    return Q(flow__isnull=False) | ~Q(campaign_id="")


def _comment_silence(cfg, now):
    """Flow leads just marked no_answer: one comment by the delivery status;
    the deal is not moved, nothing is sent."""
    for lead in WaqLead.objects.filter(
        _flow_lead_q(), state=WaqLead.STATE_NO_ANSWER, no_answer_at=now, replied_at__isnull=True
    ):
        comment = SILENCE_COMMENTS.get(lead.delivery_status, SILENCE_UNDELIVERED_COMMENT)
        _timeline_comment(cfg, lead, comment)


def _replied_and_quiet_q(now):
    """Answered at least once, nothing inbound for REPLIED_CLOSE_AFTER (a lead
    from before last_inbound_at existed: its first answer counts)."""
    deadline = now - REPLIED_CLOSE_AFTER
    return Q(replied_at__isnull=False) & (
        Q(last_inbound_at__lte=deadline) | Q(last_inbound_at__isnull=True, replied_at__lte=deadline)
    )


def _close_after_reply(cfg, now):
    """Flow leads that answered but still wait (BOT, WHO / COMPANY, an unclear
    reply, a reaction...) with no inbound message for a day: no_answer, one
    comment; the deal is not moved, nothing is sent. Leads without a flow keep
    the old behaviour (only never-answered leads are closed)."""
    closed = 0
    for lead in WaqLead.objects.filter(WaqLead.awaiting_reply_q(), _flow_lead_q(), _replied_and_quiet_q(now)):
        # Conditional claim: a message handled meanwhile (process_reply holds
        # the row lock and moves last_inbound_at) keeps the dialogue open.
        done = WaqLead.objects.filter(WaqLead.awaiting_reply_q(), _replied_and_quiet_q(now), pk=lead.pk).update(
            state=WaqLead.STATE_NO_ANSWER, no_answer_at=now
        )
        if not done:
            continue
        closed += 1
        _timeline_comment(cfg, lead, REPLIED_CLOSE_COMMENT)
    return closed


def _claim_undelivered_notice(lead_pk, now):
    """Claim the 2 h notice of one lead. Re-checks everything under the UPDATE:
    an overlapping run, a delivered / failed status or a reply committed since
    the scheduler's SELECT must not produce a second (or a wrong) notice."""
    return bool(
        WaqLead.objects.filter(
            WaqLead.awaiting_reply_q(),
            pk=lead_pk,
            undelivered_noticed_at__isnull=True,
            delivery_status__in=("", "sent"),
            replied_at__isnull=True,
        ).update(undelivered_noticed_at=now)
    )


def _notice_undelivered(cfg, now):
    """Flow leads still waiting whose confirmation went out 2 h ago and has no
    delivered / read / failed yet: one comment + one notification each."""
    due = WaqLead.objects.filter(
        WaqLead.awaiting_reply_q(),
        _flow_lead_q(),
        confirmation_sent_at__lte=now - UNDELIVERED_NOTICE_AFTER,
        delivery_status__in=("", "sent"),
        undelivered_noticed_at__isnull=True,
        replied_at__isnull=True,
    ).exclude(confirmation_wamid="")
    noticed = 0
    for lead in due:
        if not _claim_undelivered_notice(lead.pk, now):
            continue
        noticed += 1
        _timeline_comment(cfg, lead, UNDELIVERED_COMMENT)
        notify.notify(lead, notify.KIND_UNDELIVERED, " · ".join(p for p in (UNDELIVERED_COMMENT, lead.project) if p))
    return noticed


# ------------------------------------------------------------------------ warmup


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def warmup_start(dialogue_id, question=None):
    """Carousel after "Yes" in a warmup flow (warmup.start)."""
    return warmup.start(dialogue_id, question)


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def warmup_bridge(dialogue_id):
    """The bridge node, bridge_delay_seconds after the carousel (warmup.bridge)."""
    return warmup.bridge(dialogue_id)


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def process_dialogue(dialogue_id, message):
    """An inbound message of a warmup dialogue (queued by the hook)."""
    return warmup.process(dialogue_id, message)


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def warmup_operator(dialogue_ids, state="operator", user=""):
    """Operator takeover / #wa_block of dialogues the hook found locked by a send."""
    return warmup.operator_takeover(dialogue_ids, state, user)


# ------------------------------------------------------------------------ statuses


def _join(*parts):
    return " · ".join(str(part) for part in parts if part not in (None, ""))


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def process_status(lead_id, status):
    """A Meta delivery status of the lead's confirmation (queued by the hook).

    Every lead: the status fields (monotonic, failed final). A lead with a flow
    also: failed -> state failed (if it was still waiting), a deal comment and
    a notification; delivered / read after the 2 h notice -> a comment.
    Repeated webhooks change nothing and repeat nothing.
    """
    status = status if isinstance(status, dict) else {}
    new = status.get("status")
    wamid = status.get("id")
    if not wamid or (new not in STATUS_RANK and new != STATUS_FAILED):
        return "ignored"
    at = hooks.message_time(status) or timezone.now()

    with transaction.atomic():
        lead = WaqLead.objects.select_for_update().filter(pk=lead_id).first()
        if lead is None or not lead.confirmation_wamid or lead.confirmation_wamid != wamid:
            return "not ours"
        current = lead.delivery_status
        current_rank = STATUS_RANK.get(current, 0)
        in_flow = flows.is_flow_lead(lead)
        late_delivery = False
        if current == STATUS_FAILED:
            return "unchanged"
        if new == STATUS_FAILED:
            if current_rank >= STATUS_RANK["delivered"]:
                # It did reach the phone: a stray failure is not trusted.
                return "unchanged"
            code = status.get("error_code")
            lead.delivery_status = STATUS_FAILED
            lead.failed_at = at
            lead.delivery_error_code = "" if code in (None, "") else str(code)[:32]
            lead.delivery_error_title = (status.get("error_title") or "")[:255]
            update = ["delivery_status", "failed_at", "delivery_error_code", "delivery_error_title"]
            if in_flow and lead.awaits_reply() and lead.replied_at is None:
                # Not delivered: nobody can answer it. Not counted by the autostop.
                lead.state = WaqLead.STATE_FAILED
                update.append("state")
        else:
            if new == "delivered" and current == "read" and lead.delivered_at is None:
                # read came first: the status stays read; only the actual
                # delivery time is kept (a late delivery, if any, was already
                # commented with the read).
                lead.delivered_at = at
                lead.save(update_fields=["delivered_at"])
                return "unchanged"
            if STATUS_RANK[new] <= current_rank:
                return "unchanged"
            # Once per lead: only the step from below delivered to delivered /
            # read (a "sent" after the 2 h notice is not a delivery).
            late_delivery = (
                STATUS_RANK[new] >= STATUS_RANK["delivered"]
                and current_rank < STATUS_RANK["delivered"]
                and lead.undelivered_noticed_at is not None
            )
            lead.delivery_status = new
            update = ["delivery_status"]
            if new == "delivered" and lead.delivered_at is None:
                lead.delivered_at = at
                update.append("delivered_at")
            if new == "read" and lead.read_at is None:
                lead.read_at = at
                update.append("read_at")
        lead.save(update_fields=update)

    if not in_flow:
        return new
    cfg = WaqSettings.load()
    if new == STATUS_FAILED:
        code_part = f"код {lead.delivery_error_code}" if lead.delivery_error_code else ""
        _timeline_comment(cfg, lead, _join(FAILED_COMMENT, code_part, lead.delivery_error_title))
        notify.notify(
            lead, notify.KIND_FAILED, _join(FAILED_COMMENT, lead.project, code_part, lead.delivery_error_title)
        )
    elif late_delivery:
        _timeline_comment(cfg, lead, LATE_DELIVERY_COMMENT)
    return new


# -------------------------------------------------------------------------- reply


def _negative_event_data(lead, replied_at):
    seconds = None
    if lead.lead_created_at:
        seconds = int((replied_at - lead.lead_created_at).total_seconds())
    return {
        "deal_id": lead.deal_id,
        "form_type": lead.form_type,
        "preferred_channel": lead.preferred_channel,
        "seconds_from_lead": seconds,
    }


def _already_processed(lead_id, message_id):
    return WaqEvent.objects.filter(
        lead_id=lead_id, kind=WaqEvent.KIND_REPLY, data__message_id=message_id
    ).exists()


def _reply_text(cfg, lead, label):
    # A lead with a flow takes every text from its flow only (empty = not sent).
    cfg = flows.effective(cfg, lead)
    if label in (classify.QUAL, classify.QUAL_QUESTION, classify.BOT):
        return {
            classify.QUAL: cfg.reply_qual,
            classify.QUAL_QUESTION: cfg.reply_qual_question,
            classify.BOT: cfg.reply_bot,
        }[label]
    if label == classify.WHO:
        project = (lead.project or "").strip() or cfg.project_fallback
        return (cfg.reply_who or "").replace("{{1}}", project)
    if label == classify.COMPANY:
        return cfg.reply_company
    if label == classify.STOP:
        return cfg.reply_stop
    if label == classify.NOT_LEAD:
        return cfg.reply_not_me
    return ""


def _qualifies(label, source, in_flow):
    """QUAL, QUAL_QUESTION and BOT qualify (media comes as QUAL). In a flow only
    the "Yes" button, QUAL text and QUAL_QUESTION do: BOT and media keep the
    lead waiting there."""
    if label not in (classify.QUAL, classify.QUAL_QUESTION, classify.BOT):
        return False
    if in_flow and (label == classify.BOT or source == WaqLead.SOURCE_MEDIA):
        return False
    return True


def _opt_out(phone, reason, now):
    WaqPhone.objects.get_or_create(phone=phone)
    row = WaqPhone.objects.select_for_update().get(phone=phone)
    if not row.opted_out:
        row.opted_out = True
        row.opted_out_at = now
        row.opt_out_reason = reason
        row.save(update_fields=["opted_out", "opted_out_at", "opt_out_reason"])


# _process_reply() results that process_reply() finishes itself.
NOT_WAITING = "not waiting"
NOT_WAITING_JOURNALED = "not waiting (journaled)"
FORM_OUTSIDE = "form outside warmup"
FORM_OUTSIDE_COMMENT = "AI: ответ формы вне прогрева"


@shared_task(queue=QUEUE, acks_late=False, ignore_result=True)
def process_reply(lead_id, message):
    """A customer's reply to the template (queued by the hook).

    The hook queued it while the lead still waited; if the lead was qualified
    in between (e.g. "Yes" and a question right after it) and has an
    answering warmup dialogue, the message belongs to that dialogue."""
    result = _process_reply(lead_id, message)
    if result in (NOT_WAITING, NOT_WAITING_JOURNALED):
        handed = _hand_to_dialogue(lead_id, message, journaled=result == NOT_WAITING_JOURNALED)
        return handed or NOT_WAITING
    if result == FORM_OUTSIDE:
        lead = WaqLead.objects.select_related("flow").filter(pk=lead_id).first()
        if lead is not None:
            _timeline_comment(WaqSettings.load(), lead, FORM_OUTSIDE_COMMENT)
        return "ignored"
    return result


def _hand_to_dialogue(lead_id, message, journaled):
    """The lead's answering warmup dialogue takes the message (its own dedup
    by message id); None if there is none."""
    from .models import WaqDialogue

    if not isinstance(message, dict) or not message.get("id"):
        return None
    dialogue = (
        WaqDialogue.objects.filter(lead_id=lead_id, state__in=WaqDialogue.ANSWERING_STATES).only("id").first()
    )
    if dialogue is None:
        return None
    return warmup.process(dialogue.id, message, journaled=journaled)


def _process_reply(lead_id, message):
    message = message if isinstance(message, dict) else {}
    message_id = message.get("id")
    if not message_id:
        return "no message id"

    # Meta's time of the message: a reply sent before the scheduler gave up
    # (no_answer) is still handled even if it is processed after that.
    message_at = hooks.message_time(message)

    # Cheap pre-check before any paid call; repeated under the lock below.
    lead = WaqLead.objects.filter(pk=lead_id).first()
    if lead is None or not lead.accepts_reply(message_at):
        return NOT_WAITING
    if _already_processed(lead_id, message_id):
        return "duplicate"

    # Matched to a lead that takes a reply and not a duplicate: journal it
    # before it is classified (never changes the handling, see journal.py).
    journal.record_inbound(lead, message)

    buttons = WaqSettings.load()
    label, source = classify.classify_local(message, buttons.button_yes_texts, buttons.button_no_texts)
    # A WhatsApp Flow answer without a warmup dialogue: never an answer to the
    # template (never to the classifier: a false QUAL would move the deal).
    form_outside = str(message.get("payload") or "") == classify.PAYLOAD_FORM
    if form_outside:
        label, source = classify.IGNORED, None
    llm_error = None
    llm_error_kind = None
    if label is None:
        try:
            label = classify.classify_text(classify.message_text(message), lead.project)
            source = WaqLead.SOURCE_LLM
        except classify.ClassifierUnavailable as exc:
            llm_error = str(exc)[:1000]
            llm_error_kind = exc.kind
            label = classify.UNSURE
        except Exception as exc:  # belt and braces: never let the LLM step crash the reply
            llm_error = f"{type(exc).__name__}: {str(exc)[:500]}"
            llm_error_kind = type(exc).__name__
            label = classify.UNSURE
        if label == classify.UNSURE and llm_error is None:
            llm_error = "model is not sure"
            llm_error_kind = "unsure"

    in_flow = flows.is_flow_lead(lead)
    is_qual = _qualifies(label, source, in_flow)
    # A flow lead: media, an ignored type that is still the customer's message
    # (sticker, location, contact, ...) and a model "not sure" are an unclear
    # answer. An unavailable model is not: that stays an outage (alert).
    unclear = in_flow and not form_outside and (
        source == WaqLead.SOURCE_MEDIA
        or (label == classify.IGNORED and message.get("type") not in NOT_AN_ANSWER_TYPES)
        or (label == classify.UNSURE and llm_error_kind == "unsure")
    )

    now = timezone.now()
    if label == classify.NOT_LEAD:
        WaqSettings.load()  # the row must exist before it is locked below
    with transaction.atomic():
        if label == classify.NOT_LEAD:
            # Lock order settings -> lead -> phone, as in the gate: the autostop
            # check below happens in this same transaction.
            locked_cfg = WaqSettings.objects.select_for_update(of=("self",)).get(pk=WaqSettings.SINGLETON_PK)
        # May wait here while the gate holds this row during a template POST
        # (bounded by the Graph timeout); this runs on the waq worker, not on
        # the inbound path.
        lead = WaqLead.objects.select_for_update().filter(pk=lead_id).first()
        if lead is None or not lead.accepts_reply(message_at):
            return NOT_WAITING_JOURNALED  # journaled above
        if _already_processed(lead_id, message_id):
            return "duplicate"
        if lead.answered_before_no_answer(message_at):
            # The customer answered in time: reopen the dialogue, then handle
            # the reply as usual (no_answer -> qualified / not_lead / stopped).
            lead.state = (
                WaqLead.STATE_REMINDER_SENT if lead.reminder_sent_at else
                WaqLead.STATE_CONFIRMATION_SENT if lead.confirmation_sent_at else
                WaqLead.STATE_CONFIRMATION_UNKNOWN
            )
            lead.no_answer_at = None
            lead.save(update_fields=["state", "no_answer_at"])
        WaqEvent.objects.create(
            lead=lead,
            kind=WaqEvent.KIND_REPLY,
            data={"message_id": message_id, "type": message.get("type"), "class": label, "source": source},
        )
        # Any inbound message is an answer: no reminder, no no_answer after it.
        update = []
        if lead.replied_at is None:
            lead.replied_at = now
            update.append("replied_at")
        # The latest inbound message (a flow lead is closed a day after it).
        lead.last_inbound_at = now
        update.append("last_inbound_at")
        warmup_dialogue = None
        if is_qual:
            lead.state = WaqLead.STATE_QUALIFIED
            lead.outcome_source = source or ""
            update += ["state", "outcome_source"]
            if warmup.applies(lead):
                # The warmup dialogue replaces reply_qual; created with the
                # qualification, started by its own task after the commit.
                warmup_dialogue = warmup.create_dialogue(lead, now, message_at)
        elif label in (classify.NOT_LEAD, classify.STOP):
            is_stop = label == classify.STOP
            lead.state = WaqLead.STATE_STOPPED if is_stop else WaqLead.STATE_NOT_LEAD
            lead.outcome_source = source or ""
            update += ["state", "outcome_source"]
        if update:
            lead.save(update_fields=update)

        if label == classify.IGNORED and not unclear:
            return FORM_OUTSIDE if form_outside else "ignored"
        if label == classify.UNSURE:
            WaqEvent.objects.create(
                lead=lead,
                kind=WaqEvent.KIND_LLM_ERROR,
                data={"deal_id": lead.deal_id, "error_kind": llm_error_kind, "error": llm_error},
            )
        elif label in (classify.NOT_LEAD, classify.STOP):
            _opt_out(lead.phone, "stop" if is_stop else "not_me", now)
            WaqEvent.objects.create(
                lead=lead,
                kind=WaqEvent.KIND_STOP if is_stop else WaqEvent.KIND_NEGATIVE_REPLY,
                data=_negative_event_data(lead, now),
            )
            if not is_stop:
                # Before any external call: a crash later must not skip the autostop.
                _autostop_if_needed(locked_cfg, now)
        # WHO / COMPANY (and BOT / an unclear answer in a flow): the lead keeps waiting.

    cfg = WaqSettings.load()

    if warmup_dialogue is not None:
        question = classify.message_text(message) if label == classify.QUAL_QUESTION else None
        warmup.queue_start(warmup_dialogue.id, question or None)

    if unclear:
        return _handle_unclear(cfg, lead)

    if label == classify.UNSURE:
        _timeline_comment(cfg, lead, "AI: не классифицировано")
        alerts.send_alert(
            f"LLM unavailable [{llm_error_kind}], reply not classified, no answer sent "
            f"(deal {lead.deal_id}): {llm_error}"
        )
        return "unclassified"

    # 1. Reply to the customer. Only the manual stop blocks it (autostop is
    #    about templates; the customer wrote to us first). The closing reply
    #    belongs to the state this message set; WHO/COMPANY only while waiting.
    closing_state = lead.state if lead.state in CLOSING_STATES else None
    # A warmup dialogue answers with its carousel instead (warmup.start).
    reply = "" if warmup_dialogue is not None else (_reply_text(cfg, lead, label) or "").strip()
    reply_status = _send_reply(lead.id, reply, closing_state) if reply else REPLY_EMPTY
    # 2. The operator sees every message the bot actually sent.
    if reply_status == REPLY_SENT:
        _show_in_open_line(cfg, lead, reply)

    # 3. Deal: stage/responsible only for a qualified lead; a timeline comment
    #    for every outcome (Bitrix actions run even under the manual stop).
    deal_failed = False
    if is_qual:
        contact_note, deal_failed = _update_deal(cfg, lead) or ("", False)
        detail = MEDIA_LABEL if source == WaqLead.SOURCE_MEDIA else COMMENT_LABELS[label]
        parts = [
            "AI: КВАЛ",
            DEAL_NOT_UPDATED if deal_failed else "",
            detail,
            lead.project or "",
            lead.form_type or "",
            contact_note,
        ]
    elif label == classify.BOT:
        # Only in a flow: answered, but not a qualification.
        parts = ["AI: " + COMMENT_LABELS[label], lead.project or "", lead.form_type or ""]
    elif label == classify.NOT_LEAD:
        detail = NOT_LEAD_BUTTON_LABEL if source == WaqLead.SOURCE_BUTTON else NOT_LEAD_TEXT_LABEL
        parts = ["AI: НЕ ЛИД", detail]
    else:
        parts = [OUTCOME_COMMENTS[label]]
    if reply_status in REPLY_NOTES:
        parts.append(REPLY_NOTES[reply_status])
    _timeline_comment(cfg, lead, " · ".join(part for part in parts if part))
    if deal_failed:
        # A flow lead only: qualified, the deal is not. No retry - a person
        # moves it by hand.
        alerts.send_alert(f"qualified, but the deal stage was not changed (deal {lead.deal_id}): crm.deal.update failed")
        project_name = (lead.project or "").strip() or "—"
        notify.notify(lead, notify.KIND_DEAL_NOT_UPDATED, f"{DEAL_NOT_UPDATED_NOTICE} · {project_name}")

    # 4. A question in a flow: a person gets it verbatim right away (one
    #    notification per inbound message - duplicates stopped above).
    # (A warmup dialogue answers the question itself and notifies when it cannot.)
    if in_flow and label == classify.QUAL_QUESTION and warmup_dialogue is None:
        notify.notify(lead, notify.KIND_QUESTION, notify.question_text(lead, classify.message_text(message)))

    if is_qual:
        return "qualified"
    if label == classify.NOT_LEAD:
        return "not_lead"
    if label == classify.STOP:
        return "stopped"
    return label.lower()


def _clarify_buttons(cfg):
    """(yes, no) titles of the clarify buttons: the first configured text of
    the template's buttons (button_yes_texts / button_no_texts), or None if
    either is missing or too long for an interactive button."""
    titles = []
    for texts in (cfg.button_yes_texts, cfg.button_no_texts):
        first = next((line.strip() for line in str(texts or "").splitlines() if line.strip()), "")
        if not first or len(first) > BUTTON_TITLE_MAX:
            return None
        titles.append(first)
    return tuple(titles)


def _handle_unclear(cfg, lead):
    """A flow lead's reply the bot did not understand. First time: one
    clarifying question with the yes / no buttons (if configured). Second time,
    or nothing to ask with: nothing to the customer, a person looks at it.
    The lead keeps waiting, the deal is not moved."""
    effective = flows.effective(cfg, lead)
    text = ""
    if lead.clarify_sent_at is not None:
        status = CLARIFY_ALREADY
    else:
        project = (lead.project or "").strip() or effective.project_fallback
        text = (effective.reply_clarify or "").replace("{{1}}", project).strip()
        buttons = _clarify_buttons(cfg) if text else None
        if text and buttons is None:
            _record_failure(lead, WaqEvent.KIND_MISCONFIGURED, "clarify: no usable button texts (max 20 chars)")
        if not text or buttons is None:
            _timeline_comment(cfg, lead, CLARIFY_OFF_COMMENT)
            return "unclear"
        status = _send_clarify(lead.id, text, buttons)

    if status == CLARIFY_SENT:
        _show_in_open_line(cfg, lead, text)
        _timeline_comment(cfg, lead, CLARIFY_COMMENT)
        return "clarified"
    if status == CLARIFY_ALREADY:
        _timeline_comment(cfg, lead, CLARIFY_AGAIN_COMMENT)
        project_name = (lead.project or "").strip() or "—"
        notify.notify(lead, notify.KIND_UNCLEAR, f"{CLARIFY_AGAIN_NOTICE} · {project_name}")
        return "unclear_again"
    _timeline_comment(cfg, lead, f"{CLARIFY_NOT_SENT_COMMENT}: {CLARIFY_NOT_SENT_NOTES[status]}")
    if status == REPLY_FAILED:
        alerts.send_alert(f"clarify not sent (deal {lead.deal_id}): send error, see the reply_error event")
    return "unclear"


# ------------------------------------------------------------- reply side effects


def _record_failure(lead, kind, error):
    try:
        WaqEvent.objects.create(lead=lead, kind=kind, data={"deal_id": lead.deal_id, "error": str(error)[:1000]})
    except Exception as exc:
        logger.error("waq: could not record %s: %s", kind, exc)


def _send_reply(lead_id, text, closing_state=None):
    """Session text message (the customer's reply opened the window).

    Runs under the lead's row lock, so two replies for one lead never race:
    the lead state and the manual stop are both read right before the request.
    Returns REPLY_SENT / REPLY_CLOSED / REPLY_MANUAL_STOP / REPLY_FAILED. The
    autostop does not apply here: it only blocks templates (see gate.py).
    """
    with transaction.atomic():
        lead = WaqLead.objects.select_for_update().get(pk=lead_id)
        # The closing reply belongs to the state this message set; any other
        # reply (WHO/COMPANY) only while the lead still awaits a reply.
        allowed = lead.state == closing_state if closing_state else lead.awaits_reply()
        if not allowed:
            return REPLY_CLOSED
        cfg = WaqSettings.objects.select_related("phone", "phone__waba").get(pk=WaqSettings.SINGLETON_PK)
        if not flows.effective(cfg, lead).enabled:
            # Manual stop is the emergency brake: no outbound WhatsApp at all.
            # A lead with a flow follows the flow's switch, any other the global one.
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, "suppressed: manual stop")
            return REPLY_MANUAL_STOP
        if cfg.phone is None or not cfg.phone.phone_id or not cfg.phone.waba_id:
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, "no sender phone")
            return REPLY_FAILED
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": lead.phone.lstrip("+"),
            "type": "text",
            "text": {"body": text},
        }
        try:
            response = post_message(cfg.phone, payload)
        except Exception as exc:
            logger.error("waq: bot reply failed for deal %s: %s", lead.deal_id, exc)
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, exc)
            return REPLY_FAILED
        journal.record_reply(lead, payload, wamid_of(response))  # written after the commit
        return REPLY_SENT


def _send_clarify(lead_id, text, buttons):
    """The clarifying question: one interactive message with the yes / no
    buttons (same payloads as the template's quick replies), sent right after
    the customer's message, so the 24 h window is open.

    At most one ATTEMPT per lead: clarify_sent_at is set and committed under
    the lead's row lock BEFORE the Graph request and stays set whatever happens
    next (an error, a lost answer, a dead worker) - never asked again, neither
    now nor for a later message. Only while the lead still waits, only under
    the flow's switch and test numbers.
    """
    yes_title, no_title = buttons
    with transaction.atomic():
        lead = WaqLead.objects.select_for_update().get(pk=lead_id)
        if lead.clarify_sent_at is not None:
            return CLARIFY_ALREADY
        if not lead.awaits_reply():
            return REPLY_CLOSED
        cfg = WaqSettings.objects.select_related("phone", "phone__waba").get(pk=WaqSettings.SINGLETON_PK)
        effective = flows.effective(cfg, lead)
        if not effective.enabled:
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, "clarify suppressed: manual stop")
            return REPLY_MANUAL_STOP
        if not effective.allows_phone(lead.phone):
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, "clarify suppressed: not a test number")
            return CLARIFY_NOT_TEST_PHONE
        if cfg.phone is None or not cfg.phone.phone_id or not cfg.phone.waba_id:
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, "clarify: no sender phone")
            return REPLY_FAILED
        # The attempt is recorded (committed with this block) before the request.
        lead.clarify_sent_at = timezone.now()
        lead.save(update_fields=["clarify_sent_at"])
        sender = cfg.phone
        payload = {
            "messaging_product": "whatsapp",
            "to": lead.phone.lstrip("+"),
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": text},
                "action": {
                    "buttons": [
                        {"type": "reply", "reply": {"id": classify.PAYLOAD_YES, "title": yes_title}},
                        {"type": "reply", "reply": {"id": classify.PAYLOAD_NO, "title": no_title}},
                    ]
                },
            },
        }

    # The request, holding the lead row again (a reply closing the dialogue in
    # between wins: nothing is sent, the attempt stays recorded).
    with transaction.atomic():
        lead = WaqLead.objects.select_for_update().get(pk=lead_id)
        if not lead.awaits_reply():
            return REPLY_CLOSED
        try:
            response = post_message(sender, payload)
        except Exception as exc:
            logger.error("waq: clarify failed for deal %s: %s", lead.deal_id, exc)
            _record_failure(lead, WaqEvent.KIND_REPLY_ERROR, f"clarify: {exc}")
            return REPLY_FAILED
        # A tap on its buttons quotes this wamid: the hook matches it to this lead.
        lead.clarify_wamid = (wamid_of(response) or "")[:255]
        lead.save(update_fields=["clarify_wamid"])
        journal.record_clarify(lead, payload, wamid_of(response))  # written after the commit
        return CLARIFY_SENT


def _app_instance(cfg):
    from separator.bitrix import utils as bitrix_utils

    line = cfg.phone.line if cfg.phone is not None else None
    if line is None:
        return None
    return bitrix_utils.get_line_app_instance(line, "waba")


def _show_in_open_line(cfg, lead, text):
    """System message in the open line chat, so the operator sees the bot reply."""
    try:
        from separator.bitrix import tasks as bitrix_tasks

        line = cfg.phone.line if cfg.phone is not None else None
        appinstance = _app_instance(cfg)
        if appinstance is None or line is None or line.connector_id is None:
            raise Exception("sender phone is not connected to a Bitrix open line")
        bitrix_tasks.send_messages.apply_async(
            args=[str(appinstance.id), lead.phone, text, line.connector.code, line.line_id],
            kwargs={"manager_id": 0},
            countdown=OPEN_LINE_DELAY_SECONDS,
        )
    except Exception as exc:
        logger.error("waq: open line message failed for deal %s: %s", lead.deal_id, exc)
        _record_failure(lead, WaqEvent.KIND_BITRIX_ERROR, f"open line: {exc}")


def _update_deal(cfg, lead):
    """Stage and responsible of a qualified lead's deal, in one crm.deal.update.

    A lead with a flow: stage and responsible from the flow only; an empty
    responsible there leaves the deal's (and the contact's) responsible as it
    is. A flow responsible goes to the deal's contact first, then to the deal
    (a Bitrix robot on the stage must already see the new responsible). Returns
    (contact_note, deal_failed): contact_note is CONTACT_NOT_REASSIGNED for the
    deal comment when that part failed, else "". deal_failed (a flow lead only)
    is True when crm.deal.update raised or did not answer with a true `result`;
    a lead without a flow is never flagged (its behaviour is unchanged).
    """
    effective = flows.effective(cfg, lead)
    fields = {}
    if effective.qualified_stage_id:
        fields["STAGE_ID"] = effective.qualified_stage_id
    if effective.responsible_user_id:
        fields["ASSIGNED_BY_ID"] = effective.responsible_user_id
    if not fields:
        return "", False
    reassign_contact = effective.in_flow and bool(effective.responsible_user_id)
    contact_done = False
    deal_failed = False
    try:
        from separator.bitrix.crest import call_method

        appinstance = _app_instance(cfg)
        if appinstance is None:
            raise Exception("no Bitrix app instance for the sender line")
        if reassign_contact:
            # The deal is updated whatever happens to the contact.
            contact_done = _reassign_contact(call_method, appinstance, lead, effective.responsible_user_id)
        answer = call_method(appinstance, "crm.deal.update", {"id": lead.deal_id, "fields": fields})
        if effective.in_flow and not (isinstance(answer, dict) and answer.get("result")):
            deal_failed = True
            logger.error("waq: crm.deal.update failed for deal %s: unexpected answer", lead.deal_id)
            _record_failure(lead, WaqEvent.KIND_BITRIX_ERROR, "crm.deal.update: unexpected answer")
    except Exception as exc:
        deal_failed = effective.in_flow
        logger.error("waq: crm.deal.update failed for deal %s: %s", lead.deal_id, exc)
        _record_failure(lead, WaqEvent.KIND_BITRIX_ERROR, f"crm.deal.update: {exc}")
    return (CONTACT_NOT_REASSIGNED if reassign_contact and not contact_done else ""), deal_failed


def _reassign_contact(call_method, appinstance, lead, user_id):
    """crm.deal.get -> CONTACT_ID -> crm.contact.update ASSIGNED_BY_ID.
    True on success. A deal without a contact or any failure: an alert (and a
    bitrix_error event for a failed call), False. Never raises."""
    step = "crm.deal.get"
    try:
        deal = call_method(appinstance, "crm.deal.get", {"id": lead.deal_id})
        result = deal.get("result") if isinstance(deal, dict) else None
        contact_id = result.get("CONTACT_ID") if isinstance(result, dict) else None
        if contact_id in (None, "", "0", 0):
            alerts.send_alert(f"contact not reassigned (deal {lead.deal_id}): the deal has no contact")
            return False
        step = "crm.contact.update"
        answer = call_method(
            appinstance, "crm.contact.update", {"id": contact_id, "fields": {"ASSIGNED_BY_ID": user_id}}
        )
        if not (isinstance(answer, dict) and answer.get("result")):
            error = "unexpected answer"
        else:
            return True
    except Exception as exc:
        # crest.call_method puts the request into the exception text: only
        # its type and HTTP status are logged and stored.
        error = alerts.error_brief(exc)
    logger.error("waq: %s failed for deal %s: %s", step, lead.deal_id, error)
    _record_failure(lead, WaqEvent.KIND_BITRIX_ERROR, f"{step}: {error}")
    alerts.send_alert(f"contact not reassigned (deal {lead.deal_id}): {step} failed")
    return False


def _timeline_comment(cfg, lead, comment):
    try:
        from separator.bitrix.crest import call_method

        appinstance = _app_instance(cfg)
        if appinstance is None:
            raise Exception("no Bitrix app instance for the sender line")
        call_method(
            appinstance,
            "crm.timeline.comment.add",
            {"fields": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal", "COMMENT": comment}},
        )
    except Exception as exc:
        logger.error("waq: timeline comment failed for deal %s: %s", lead.deal_id, exc)
        _record_failure(lead, WaqEvent.KIND_BITRIX_ERROR, f"crm.timeline.comment.add: {exc}")


# ----------------------------------------------------------------------- autostop


def check_autostop():
    """Stand-alone check (own transaction); process_reply uses _autostop_if_needed."""
    WaqSettings.load()
    with transaction.atomic():
        cfg = WaqSettings.objects.select_for_update().get(pk=WaqSettings.SINGLETON_PK)
        return _autostop_if_needed(cfg, timezone.now())


def _autostop_if_needed(cfg, now):
    """After a NOT_LEAD: >=3 negative replies in 24h, or >=5 confirmations in
    24h with more than 30% negative replies -> stop templates until cleared by
    hand. `cfg` must be locked (select_for_update) by the caller's transaction."""
    if cfg.autostop_active:
        return False
    since = now - timedelta(hours=24)
    negatives = WaqEvent.objects.filter(kind=WaqEvent.KIND_NEGATIVE_REPLY, created_at__gte=since).count()
    # Attempts, like the caps: a timed-out confirmation may well have arrived.
    confirmations = WaqLead.objects.filter(confirmation_attempted_at__gte=since).count()
    reason = ""
    if negatives >= AUTOSTOP_NEGATIVE_ABS:
        reason = f"{negatives} negative replies in 24h"
    elif confirmations >= AUTOSTOP_MIN_CONFIRMATIONS and negatives / confirmations > AUTOSTOP_NEGATIVE_SHARE:
        reason = f"{negatives} negative replies to {confirmations} confirmations in 24h"
    if not reason:
        return False
    cfg.autostop_active = True
    cfg.autostop_reason = reason
    cfg.autostop_at = now
    cfg.save(update_fields=["autostop_active", "autostop_reason", "autostop_at"])
    WaqEvent.objects.create(
        kind=WaqEvent.KIND_AUTOSTOP,
        data={"reason": reason, "negatives": negatives, "confirmations": confirmations},
    )
    alerts.alert_on_commit(f"AUTOSTOP: {reason}. Templates stopped until cleared in the admin.")
    return True
