"""Inbound hook + the WABA webhook branches added for waq."""

import json
from datetime import timedelta

import pytest
from django.utils import timezone

from separator.waba import utils as waba_utils
from separator.waba.models import Phone
from separator.waq import hooks, tasks
from separator.waq.models import WaqEvent, WaqLead

from .conftest import CUSTOMER, make_lead

pytestmark = pytest.mark.django_db


@pytest.fixture()
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks.process_reply, "apply_async", lambda *a, **kw: calls.append(kw))
    return calls


def inbound(text="Yes", sender_digits=CUSTOMER.lstrip("+"), message_id="wamid.IN1"):
    return {
        "metadata": {"display_phone_number": "15550100000", "phone_number_id": "test-phone-id-1"},
        "contacts": [{"wa_id": sender_digits, "profile": {"name": "Test Person"}}],
        "messages": [
            {
                "id": message_id,
                "from": sender_digits,
                "timestamp": "1791800000",
                "type": "text",
                "text": {"body": text},
            }
        ],
    }


def waiting_lead(**overrides):
    values = {
        "state": WaqLead.STATE_CONFIRMATION_SENT,
        "confirmation_sent_at": timezone.now() - timedelta(hours=1),
    }
    values.update(overrides)
    return make_lead(**values)


def test_unknown_number_queues_nothing(cfg, queued):
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["not ours"]
    assert queued == []


def test_waiting_lead_gets_its_reply_queued(cfg, queued):
    lead = waiting_lead()
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["queued"]
    kwargs = queued[0]
    assert kwargs["retry"] is False
    lead_id, message = kwargs["args"]
    assert lead_id == lead.id
    assert message == {
        "id": "wamid.IN1",
        "type": "text",
        "timestamp": "1791800000",
        "text": "Yes",
        "payload": None,
    }
    # The customer's profile name never travels into the task.
    assert "Test Person" not in json.dumps(kwargs["args"])


def test_qualified_or_old_leads_are_not_picked_up(cfg, queued):
    waiting_lead(state=WaqLead.STATE_QUALIFIED)
    waiting_lead(confirmation_sent_at=timezone.now() - timedelta(days=8))
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["not ours"]
    assert queued == []


def test_reply_to_another_business_number_is_ignored(cfg, queued, sender):
    waiting_lead()
    other = Phone.objects.create(phone="+15550100099", phone_id="test-phone-id-2", waba=sender.waba)
    assert hooks.handle_inbound_value(inbound(), other) == ["other sender"]
    assert queued == []


def test_button_reply_is_slimmed(cfg, queued):
    waiting_lead()
    value = inbound()
    value["messages"][0] = {
        "id": "wamid.IN2",
        "from": CUSTOMER.lstrip("+"),
        "type": "button",
        "button": {"text": "Test Button Label", "payload": "waq:yes"},
        "context": {"id": "wamid.OUT"},
    }
    hooks.handle_inbound_value(value, cfg.phone)
    message = queued[0]["args"][1]
    assert message["type"] == "button"
    assert message["text"] == "Test Button Label"
    assert message["payload"] == "waq:yes"


def test_tap_on_an_interactive_button_is_slimmed_like_a_template_button(cfg, queued):
    from separator.waq import classify

    waiting_lead()
    value = inbound()
    value["messages"][0] = {
        "id": "wamid.IN3",
        "from": CUSTOMER.lstrip("+"),
        "type": "interactive",
        "interactive": {"type": "button_reply", "button_reply": {"id": "waq:no", "title": "Test Button Label"}},
        "context": {"id": "wamid.OUT"},
    }
    hooks.handle_inbound_value(value, cfg.phone)
    message = queued[0]["args"][1]
    assert message["type"] == "interactive"
    assert message["text"] == "Test Button Label"
    assert message["payload"] == "waq:no"
    # Same class and source as the template's "no" button.
    assert classify.classify_local(message) == (classify.NOT_LEAD, "button")
    assert classify.classify_local({**message, "payload": "waq:yes"}) == (classify.QUAL, "button")


def test_exception_inside_the_hook_never_escapes(cfg, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(WaqLead.objects, "filter", boom)
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["error"]
    monkeypatch.setattr(hooks, "normalize_phone", boom)
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["error"]


def test_queue_failure_never_escapes(cfg, monkeypatch):
    waiting_lead()

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.process_reply, "apply_async", broker_down)
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["error"]


def _webhook(field, value, waba_id="test-waba-1"):
    return json.dumps({"object": "whatsapp_business_account", "entry": [{"id": waba_id, "changes": [{"field": field, "value": value}]}]})


@pytest.fixture()
def unsigned(settings, monkeypatch):
    settings.WABA_VERIFY_SIGNATURE = False
    from separator.attribution import tasks as attribution_tasks

    monkeypatch.setattr(attribution_tasks.resolve, "delay", lambda *a, **kw: None)


def test_failing_waq_hook_does_not_stop_the_bitrix_path(cfg, unsigned, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("waq exploded")

    monkeypatch.setattr(hooks, "handle_inbound_value", boom)
    result = waba_utils.event_processing(raw_body=_webhook("messages", inbound()))
    # The flow went past the hook and reached the open-line step.
    assert result == "WABA phone is not connected to Bitrix line"


def test_event_processing_calls_the_waq_hook(cfg, unsigned, queued):
    waiting_lead()
    waba_utils.event_processing(raw_body=_webhook("messages", inbound()))
    assert len(queued) == 1


@pytest.fixture()
def queued_alerts(monkeypatch):
    """Alerts queued for the waq worker (tasks.deliver_alert)."""
    calls = []
    monkeypatch.setattr(tasks.deliver_alert, "apply_async", lambda *a, **kw: calls.append(kw))
    return calls


def test_quality_update_is_recorded_and_its_alert_queued(cfg, unsigned, alerts_sent, queued_alerts):
    value = {"display_phone_number": "15550100000", "event": "FLAGGED", "current_limit": "TIER_1K"}
    result = waba_utils.event_processing(raw_body=_webhook("phone_number_quality_update", value))
    assert result == "phone quality update recorded"
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_QUALITY)
    assert event.data["event"] == "FLAGGED"
    assert alerts_sent == []  # no Telegram call from the webhook path
    assert len(queued_alerts) == 1 and "FLAGGED" in queued_alerts[0]["args"][0]
    assert queued_alerts[0]["retry"] is False and queued_alerts[0]["connection"] is not None


def test_quality_update_survives_a_broker_failure(cfg, unsigned, monkeypatch, alerts_sent):
    def broker_down(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.deliver_alert, "apply_async", broker_down)
    value = {"display_phone_number": "15550100000", "event": "DOWNGRADE"}
    assert waba_utils.event_processing(raw_body=_webhook("phone_number_quality_update", value))
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_QUALITY).count() == 1
    assert alerts_sent == []


def test_webhook_alerts_never_wait_for_telegram(cfg, unsigned, monkeypatch, queued_alerts):
    """A hanging Telegram would block worker-waba: the webhook path must not call it."""
    from separator.waq import alerts

    def hanging_telegram(text):
        raise AssertionError("Telegram called from the webhook path")

    monkeypatch.setattr(alerts, "send_alert", hanging_telegram)
    quality = {"display_phone_number": "15550100000", "event": "FLAGGED"}
    waba_utils.event_processing(raw_body=_webhook("phone_number_quality_update", quality))
    template = _webhook("message_template_status_update", _template_value("request_details_offer"))
    waba_utils.event_processing(raw_body=template)
    assert len(queued_alerts) == 2


def test_queued_alert_is_delivered_by_the_waq_worker(alerts_sent):
    tasks.deliver_alert("test alert text")
    assert alerts_sent == ["test alert text"]
    assert tasks.deliver_alert.queue == "waq"


def _template_value(name, event="REJECTED"):
    return {
        "event": event,
        "message_template_id": 123456,
        "message_template_name": name,
        "message_template_language": "en",
        "reason": "INCORRECT_CATEGORY",
    }


def test_rejected_waq_template_is_recorded_not_raised(cfg, unsigned, alerts_sent, queued_alerts):
    raw = _webhook("message_template_status_update", _template_value("request_details_offer"))
    result = waba_utils.event_processing(raw_body=raw)
    assert "waq template status recorded" in result
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_TEMPLATE_STATUS)
    assert event.data["event"] == "REJECTED"
    assert alerts_sent == []
    assert len(queued_alerts) == 1 and "request_details_offer" in queued_alerts[0]["args"][0]


def test_paused_reminder_template_is_recorded(cfg, unsigned, alerts_sent, queued_alerts):
    raw = _webhook("message_template_status_update", _template_value("request_reminder", "PAUSED"))
    waba_utils.event_processing(raw_body=raw)
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_TEMPLATE_STATUS).count() == 1


def test_other_templates_keep_the_old_behaviour(cfg, unsigned, alerts_sent, queued_alerts):
    raw = _webhook("message_template_status_update", _template_value("someone_elses_template"))
    with pytest.raises(Exception):
        waba_utils.event_processing(raw_body=raw)
    assert WaqEvent.objects.count() == 0
    assert alerts_sent == [] and queued_alerts == []


# ------------------------------------------------------------ broker publish


def test_hook_publishes_with_short_broker_timeouts(cfg, monkeypatch):
    """A real kombu publish (in-memory broker): the message lands, and the
    connection the hook used carries 1 s timeouts and no publish retries."""
    waiting_lead()
    app = tasks.process_reply.app
    seen = {}
    real_connection_for_write = app.connection_for_write

    def recording_connection_for_write(*args, **kwargs):
        seen.update(kwargs.get("transport_options") or {})
        return real_connection_for_write("memory://", **kwargs)

    monkeypatch.setattr(app, "connection_for_write", recording_connection_for_write)
    published = []
    real_apply_async = tasks.process_reply.apply_async

    def recording_apply_async(*args, **kwargs):
        published.append(kwargs)
        return real_apply_async(*args, **kwargs)

    monkeypatch.setattr(tasks.process_reply, "apply_async", recording_apply_async)

    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["queued"]
    assert seen["socket_timeout"] == 1 and seen["socket_connect_timeout"] == 1
    assert seen["max_retries"] == 0 and seen["retry_on_timeout"] is False
    assert published[0]["retry"] is False
    assert published[0]["connection"] is not None


def test_reply_after_a_timed_out_confirmation_is_still_handled(cfg, monkeypatch, alerts_sent):
    """Meta may have delivered a confirmation whose request timed out: the
    customer's "Yes" must still reach process_reply and qualify the lead."""
    import requests

    from separator.waba import utils as waba_utils
    from separator.waq.gate import KIND_CONFIRMATION, gate

    def timed_out(**kwargs):
        raise requests.Timeout("read timed out")

    monkeypatch.setattr(waba_utils, "call_api", timed_out)
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == "failed"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_UNKNOWN
    assert lead.confirmation_sent_at is None

    queued = []
    monkeypatch.setattr(tasks.process_reply, "apply_async", lambda *a, **kw: queued.append(kw["args"]))
    value = inbound()
    value["messages"][0] = {
        "id": "wamid.YES",
        "from": CUSTOMER.lstrip("+"),
        "type": "button",
        "button": {"text": "Test Button Label", "payload": "waq:yes"},
    }
    assert hooks.handle_inbound_value(value, cfg.phone) == ["queued"]

    monkeypatch.setattr(tasks, "_send_reply", lambda *a, **kw: tasks.REPLY_EMPTY)
    monkeypatch.setattr(tasks, "_update_deal", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_timeline_comment", lambda *a, **kw: None)
    assert tasks.process_reply(*queued[0]) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED


def test_definitely_failed_confirmation_is_not_waited_on(cfg, queued):
    make_lead(state=WaqLead.STATE_FAILED, confirmation_attempted_at=timezone.now())
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["not ours"]


def test_tap_while_the_template_post_is_in_flight_is_queued(cfg, monkeypatch, queued):
    """Meta delivered, the customer tapped, the HTTP answer is still on its way:
    the lead is `received` with an attempt on record - the hook must find it."""
    from separator.waba import utils as waba_utils
    from separator.waq.gate import KIND_CONFIRMATION, gate

    seen_by_hook = []

    def slow_meta(**kwargs):
        value = inbound()
        value["messages"][0] = {
            "id": "wamid.TAP",
            "from": CUSTOMER.lstrip("+"),
            "type": "button",
            "button": {"text": "Test Button Label", "payload": "waq:yes"},
        }
        seen_by_hook.append(hooks.handle_inbound_value(value, cfg.phone))
        return {"messages": [{"id": "wamid.OUT"}]}

    monkeypatch.setattr(waba_utils, "call_api", slow_meta)
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).sent
    assert seen_by_hook == [["queued"]]
    assert queued[0]["args"][0] == lead.id


@pytest.mark.parametrize("state", [WaqLead.STATE_BLOCKED, WaqLead.STATE_FAILED, WaqLead.STATE_NO_ANSWER])
def test_closed_lead_with_an_attempt_is_not_picked_up(cfg, queued, state):
    make_lead(state=state, confirmation_attempted_at=timezone.now())
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["not ours"]


@pytest.mark.django_db(transaction=True)
def test_hook_never_waits_for_the_gate_lock_and_the_reply_waits_only_for_the_post(sender, monkeypatch):
    """Real Postgres locks: while the gate holds the lead row during a slow POST,
    the hook answers at once (plain SELECT) and process_reply waits for the row,
    then qualifies the lead; the late HTTP answer does not undo it."""
    import threading
    import time

    from django.db import connection

    from separator.waba import utils as waba_utils
    from separator.waq.gate import KIND_CONFIRMATION, gate
    from separator.waq.models import WaqSettings

    settings_row = WaqSettings.load()
    settings_row.enabled = True
    settings_row.phone = sender
    settings_row.save()

    in_flight = threading.Event()
    release = threading.Event()

    def slow_meta(**kwargs):
        in_flight.set()
        release.wait(10)
        return {"messages": [{"id": "wamid.OUT"}]}

    monkeypatch.setattr(waba_utils, "call_api", slow_meta)
    queued = []
    monkeypatch.setattr(tasks.process_reply, "apply_async", lambda *a, **kw: queued.append(kw["args"]))
    monkeypatch.setattr(tasks, "_send_reply", lambda *a, **kw: tasks.REPLY_EMPTY)
    monkeypatch.setattr(tasks, "_update_deal", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_timeline_comment", lambda *a, **kw: None)

    lead = make_lead()
    results = {}

    def run_gate():
        try:
            results["gate"] = gate(lead.id, KIND_CONFIRMATION).status
        finally:
            connection.close()

    def run_reply(args):
        try:
            started = time.monotonic()
            results["reply"] = tasks.process_reply(*args)
            results["reply_waited"] = time.monotonic() - started
        finally:
            connection.close()

    gate_thread = threading.Thread(target=run_gate)
    gate_thread.start()
    assert in_flight.wait(10)

    value = inbound()
    value["messages"][0] = {
        "id": "wamid.TAP2",
        "from": CUSTOMER.lstrip("+"),
        "type": "button",
        "button": {"text": "Test Button Label", "payload": "waq:yes"},
    }
    started = time.monotonic()
    assert hooks.handle_inbound_value(value, sender) == ["queued"]
    assert time.monotonic() - started < 1.0  # no lock wait on the inbound path

    reply_thread = threading.Thread(target=run_reply, args=(queued[0],))
    reply_thread.start()
    time.sleep(0.5)
    assert "reply" not in results  # waiting for the row the gate holds
    release.set()
    gate_thread.join(10)
    reply_thread.join(10)

    assert results["gate"] == "sent"
    assert results["reply"] == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.confirmation_wamid == "wamid.OUT"


def test_late_webhook_for_a_message_sent_before_no_answer_is_picked_up(cfg, queued):
    """The scheduler marked the lead no_answer, then Meta delivered (late) a
    message the customer had sent before that moment."""
    cut_off = timezone.now() - timedelta(minutes=5)
    make_lead(
        state=WaqLead.STATE_NO_ANSWER,
        no_answer_at=cut_off,
        confirmation_attempted_at=timezone.now() - timedelta(hours=25),
        confirmation_sent_at=timezone.now() - timedelta(hours=25),
    )
    value = inbound()
    value["messages"][0]["timestamp"] = str(int((cut_off - timedelta(minutes=1)).timestamp()))
    assert hooks.handle_inbound_value(value, cfg.phone) == ["queued"]
    value["messages"][0]["timestamp"] = str(int((cut_off + timedelta(minutes=1)).timestamp()))
    value["messages"][0]["id"] = "wamid.LATER"
    assert hooks.handle_inbound_value(value, cfg.phone) == ["not ours"]


# ------------------------------------------- a reply that quotes one of our messages


def quoting(context_id, message_id="wamid.IN9", sender_digits=CUSTOMER.lstrip("+")):
    """A tap on a button (or a quoted reply) on the message `context_id`."""
    value = inbound(sender_digits=sender_digits, message_id=message_id)
    value["messages"][0] = {
        "id": message_id,
        "from": sender_digits,
        "timestamp": "1791800000",
        "type": "button",
        "button": {"text": "Test Button Label", "payload": "waq:yes"},
        "context": {"id": context_id},
    }
    return value


def two_waiting_leads():
    """An older lead A and a newer lead B of the same number, both waiting."""
    older = waiting_lead(confirmation_wamid="wamid.A", confirmation_sent_at=timezone.now() - timedelta(hours=3))
    newer = waiting_lead(confirmation_wamid="wamid.B", confirmation_sent_at=timezone.now() - timedelta(hours=1))
    return older, newer


def queued_lead_ids(queued):
    return [kwargs["args"][0] for kwargs in queued]


def test_tap_on_an_older_confirmation_goes_to_its_own_lead(cfg, queued):
    older, _newer = two_waiting_leads()
    assert hooks.handle_inbound_value(quoting("wamid.A"), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [older.id]


def test_tap_on_a_reminder_goes_to_its_own_lead(cfg, queued):
    older, _newer = two_waiting_leads()
    WaqLead.objects.filter(pk=older.pk).update(reminder_wamid="wamid.A-REMINDER")
    assert hooks.handle_inbound_value(quoting("wamid.A-REMINDER"), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [older.id]


def test_tap_on_a_clarify_goes_to_its_own_lead(cfg, queued):
    older, _newer = two_waiting_leads()
    WaqLead.objects.filter(pk=older.pk).update(clarify_wamid="wamid.A-CLARIFY")
    assert hooks.handle_inbound_value(quoting("wamid.A-CLARIFY"), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [older.id]


def test_tap_on_the_message_of_a_closed_lead_belongs_to_nobody(cfg, queued):
    older, _newer = two_waiting_leads()
    WaqLead.objects.filter(pk=older.pk).update(state=WaqLead.STATE_QUALIFIED)
    assert hooks.handle_inbound_value(quoting("wamid.A"), cfg.phone) == ["quoted lead closed"]
    assert queued == []


def test_unknown_context_falls_back_to_the_latest_waiting_lead(cfg, queued):
    _older, newer = two_waiting_leads()
    assert hooks.handle_inbound_value(quoting("wamid.SOMETHING-ELSE"), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [newer.id]


def test_context_of_another_numbers_lead_falls_back_to_the_latest(cfg, queued):
    from .conftest import CUSTOMER_2

    _older, newer = two_waiting_leads()
    waiting_lead(phone=CUSTOMER_2, confirmation_wamid="wamid.OTHER-NUMBER")
    assert hooks.handle_inbound_value(quoting("wamid.OTHER-NUMBER"), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [newer.id]


def test_plain_text_still_goes_to_the_latest_waiting_lead(cfg, queued):
    _older, newer = two_waiting_leads()
    assert hooks.handle_inbound_value(inbound(), cfg.phone) == ["queued"]
    assert queued_lead_ids(queued) == [newer.id]
