"""gate(): every refusal reason, caps, dedup, stop list, Meta errors, concurrency."""

import threading
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import pytest
from django.db import connection
from django.utils import timezone

from separator.waba.models import Template
from separator.waq import gate as gate_module
from separator.waq.gate import KIND_CONFIRMATION, KIND_REMINDER, gate
from separator.waq.models import WaqEvent, WaqLead, WaqPhone, WaqSettings

from .conftest import CUSTOMER, CUSTOMER_2, make_lead

pytestmark = pytest.mark.django_db


def test_all_clear_sends_the_utility_template(cfg, graph, alerts_sent):
    lead = make_lead()
    result = gate(lead.id, KIND_CONFIRMATION)

    assert result.sent
    call = graph.calls[0]
    assert call["endpoint"] == "test-phone-id-1/messages"
    assert call["method"] == "post"
    payload = call["payload"]
    assert payload["to"] == CUSTOMER.lstrip("+")
    assert payload["type"] == "template"
    assert payload["template"]["name"] == "request_details_offer"
    assert payload["template"]["language"] == {"code": "en"}
    assert payload["template"]["components"] == [
        {"type": "body", "parameters": [{"type": "text", "text": "Test Project"}]},
        {
            "type": "button",
            "sub_type": "quick_reply",
            "index": "0",
            "parameters": [{"type": "payload", "payload": "waq:yes"}],
        },
        {
            "type": "button",
            "sub_type": "quick_reply",
            "index": "1",
            "parameters": [{"type": "payload", "payload": "waq:no"}],
        },
    ]

    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.confirmation_wamid == "wamid.TEST1"
    assert lead.confirmation_sent_at is not None
    # Contact time = the attempt, recorded before the request.
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at == lead.confirmation_attempted_at
    assert alerts_sent == []


def test_empty_project_uses_the_fallback(cfg, graph):
    lead = make_lead(project="")
    gate(lead.id, KIND_CONFIRMATION)
    params = graph.calls[0]["payload"]["template"]["components"][0]["parameters"]
    assert params == [{"type": "text", "text": "Test Project Fallback"}]


def test_utility_template_copy_is_not_rerouted_to_marketing_messages(cfg, graph, sender):
    Template.objects.create(
        id="tpl-1", waba=sender.waba, name="request_details_offer", lang="en", category="UTILITY", status="APPROVED"
    )
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).sent
    assert graph.calls[0]["endpoint"].endswith("/messages")
    assert "marketing" not in graph.calls[0]["endpoint"]


def test_marketing_template_copy_is_refused(cfg, graph, sender, alerts_sent, django_capture_on_commit_callbacks):
    Template.objects.create(
        id="tpl-2", waba=sender.waba, name="request_details_offer", lang="en", category="MARKETING", status="APPROVED"
    )
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        result = gate(lead.id, KIND_CONFIRMATION)
    assert result.status == gate_module.REASON_MISCONFIGURED
    assert graph.calls == []
    assert len(alerts_sent) == 1


def test_manual_stop_sends_nothing_and_keeps_the_lead(cfg, graph):
    cfg.enabled = False
    cfg.save()
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []
    lead.refresh_from_db()
    # Final: switching the bot on later never sends this lead's confirmation.
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "manual_stop"


def test_settings_are_off_by_default(db, graph, sender):
    settings_row = WaqSettings.load()
    assert settings_row.enabled is False
    settings_row.phone = sender
    settings_row.save()
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []


def test_autostop_sends_nothing(cfg, graph):
    cfg.autostop_active = True
    cfg.save()
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_AUTOSTOP
    assert graph.calls == []


def test_stop_list_blocks(cfg, graph):
    WaqPhone.objects.create(phone=CUSTOMER, opted_out=True, opted_out_at=timezone.now())
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_STOPLIST
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED
    assert lead.block_reason == "stoplist"


def test_number_contacted_within_30_days_is_blocked(cfg, graph):
    WaqPhone.objects.create(phone=CUSTOMER, last_contacted_at=timezone.now() - timedelta(days=29))
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_CONTACTED_30D
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED


def test_number_contacted_31_days_ago_is_sent(cfg, graph):
    WaqPhone.objects.create(phone=CUSTOMER, last_contacted_at=timezone.now() - timedelta(days=31))
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).sent


def _sent_leads(count, ago, field="confirmation_sent_at"):
    attempt_field = field.replace("_sent_at", "_attempted_at")
    for i in range(count):
        when = timezone.now() - ago
        make_lead(
            phone=f"+1555010{1000 + i}",
            state=WaqLead.STATE_CONFIRMATION_SENT,
            **{field: when, attempt_field: when},
        )


def test_hourly_cap_holds_the_lead_and_alerts_once_per_hour(
    cfg, graph, alerts_sent, django_capture_on_commit_callbacks
):
    _sent_leads(10, timedelta(minutes=30))
    first = make_lead()
    second = make_lead(phone=CUSTOMER_2)
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(first.id, KIND_CONFIRMATION).status == gate_module.REASON_CAP
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(second.id, KIND_CONFIRMATION).status == gate_module.REASON_CAP

    assert graph.calls == []
    first.refresh_from_db()
    assert first.state == WaqLead.STATE_HELD
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_CAP).count() == 2
    assert len(alerts_sent) == 1


def test_daily_cap(cfg, graph):
    _sent_leads(30, timedelta(hours=5))
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_CAP
    assert graph.calls == []


def test_reminders_count_toward_the_cap(cfg, graph):
    _sent_leads(10, timedelta(minutes=10), field="reminder_sent_at")
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_CAP


def test_below_the_cap_is_sent(cfg, graph):
    _sent_leads(9, timedelta(minutes=30))
    _sent_leads(1, timedelta(hours=2))
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).sent


def test_no_sender_phone_is_misconfigured(cfg, graph, alerts_sent, django_capture_on_commit_callbacks):
    cfg.phone = None
    cfg.save()
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MISCONFIGURED
    assert graph.calls == []
    assert len(alerts_sent) == 1


def test_no_template_name_is_misconfigured(cfg, graph):
    cfg.template_confirmation = ""
    cfg.save()
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MISCONFIGURED
    assert graph.calls == []


def test_meta_error_marks_failed_and_keeps_contact_time(
    cfg, graph, alerts_sent, django_capture_on_commit_callbacks
):
    graph.error = "Re-engagement message"
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == "failed"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_FAILED
    assert "Re-engagement" in lead.last_error
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_SEND_ERROR, lead=lead).exists()
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None
    assert len(alerts_sent) == 1


def test_a_repeated_task_never_sends_twice(cfg, graph):
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).sent
    assert gate(lead.id, KIND_CONFIRMATION).status == "skipped"
    assert len(graph.calls) == 1


def test_reminder_uses_the_reminder_template(cfg, graph, hour):
    lead = make_lead(state=WaqLead.STATE_CONFIRMATION_SENT, confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10))
    WaqPhone.objects.create(phone=CUSTOMER, last_contacted_at=lead.confirmation_sent_at)
    # The 30-day rule is for confirmations only: the reminder goes out.
    assert gate(lead.id, KIND_REMINDER).sent
    assert graph.calls[0]["payload"]["template"]["name"] == "request_reminder"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_REMINDER_SENT
    assert lead.reminder_wamid == "wamid.TEST1"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("known_number", [False, True], ids=["new-number", "number-seen-40-days-ago"])
def test_two_leads_for_one_number_at_once_send_exactly_one_template(sender, monkeypatch, known_number):
    """Real Postgres row locks, two threads, a slow Graph call in between.

    With a known number the WaqPhone row already exists, so the unique index
    cannot serialize the two sends - only the row locks can.
    """
    import time

    from separator.waba import utils as waba_utils

    settings_row = WaqSettings.load()
    settings_row.enabled = True
    settings_row.phone = sender
    settings_row.save()

    calls = []
    lock = threading.Lock()

    def slow_call_api(waba=None, endpoint=None, method="get", payload=None, **kwargs):
        with lock:
            calls.append(payload["to"])
        time.sleep(0.5)
        return {"messages": [{"id": f"wamid.C{len(calls)}"}]}

    monkeypatch.setattr(waba_utils, "call_api", slow_call_api)

    if known_number:
        WaqPhone.objects.create(phone=CUSTOMER, last_contacted_at=timezone.now() - timedelta(days=40))
    leads = [make_lead(), make_lead()]
    barrier = threading.Barrier(2)
    results = {}

    def run(lead_id):
        try:
            barrier.wait()
            results[lead_id] = gate(lead_id, KIND_CONFIRMATION).status
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(lead.id,)) for lead in leads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert connection.vendor == "postgresql"
    assert len(calls) == 1
    assert sorted(results.values()) == sorted(["sent", gate_module.REASON_CONTACTED_30D])
    states = sorted(WaqLead.objects.values_list("state", flat=True))
    assert states == sorted([WaqLead.STATE_CONFIRMATION_SENT, WaqLead.STATE_BLOCKED])


# ---------------------------------------------------- review fixes (at most once etc.)


def test_failed_attempts_count_toward_the_cap(cfg, graph):
    for i in range(10):
        make_lead(phone=f"+1555010{4000 + i}", state=WaqLead.STATE_FAILED, confirmation_attempted_at=timezone.now())
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_CAP


def test_stale_lead_is_never_confirmed(cfg, graph):
    lead = make_lead(received_at=timezone.now() - timedelta(minutes=31))
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_STALE
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "stale"


def test_fresh_lead_is_not_stale(cfg, graph):
    lead = make_lead(received_at=timezone.now() - timedelta(minutes=29))
    assert gate(lead.id, KIND_CONFIRMATION).sent


def _timeout(monkeypatch):
    import requests

    from separator.waba import utils as waba_utils

    calls = []

    def timed_out(**kwargs):
        calls.append(kwargs)
        raise requests.Timeout("read timed out")

    monkeypatch.setattr(waba_utils, "call_api", timed_out)
    return calls


def test_confirmation_timeout_is_final_and_counts_as_contact(cfg, monkeypatch, alerts_sent, django_capture_on_commit_callbacks):
    calls = _timeout(monkeypatch)
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == "failed"
    assert gate(lead.id, KIND_CONFIRMATION).status == "skipped"
    assert len(calls) == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_UNKNOWN  # not failed: it may be out
    # Meta may have accepted it: the number stays "contacted" for the 30 days.
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is not None
    assert WaqEvent.objects.get(kind=WaqEvent.KIND_SEND_ERROR).data["ambiguous"] is True
    assert len(alerts_sent) == 1 and "not retried" in alerts_sent[0]


def test_reminder_after_a_timeout_is_never_sent_again(cfg, monkeypatch, hour):
    calls = _timeout(monkeypatch)
    lead = make_lead(state=WaqLead.STATE_CONFIRMATION_SENT, confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10))
    assert gate(lead.id, KIND_REMINDER).status == "failed"
    # A second scheduler run (or a parallel one that waited on the lock).
    assert gate(lead.id, KIND_REMINDER).status == "skipped"
    assert len(calls) == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.reminder_attempted_at is not None


class WorkerKilled(BaseException):
    pass


def test_worker_dying_during_the_request_never_leads_to_a_resend(cfg, monkeypatch):
    from separator.waba import utils as waba_utils

    calls = []

    def dies(**kwargs):
        calls.append(kwargs)
        raise WorkerKilled()

    monkeypatch.setattr(waba_utils, "call_api", dies)
    lead = make_lead()
    with pytest.raises(WorkerKilled):
        gate(lead.id, KIND_CONFIRMATION)
    # Redelivered task: the attempt is on record, nothing is sent again.
    assert gate(lead.id, KIND_CONFIRMATION).status == "skipped"
    assert len(calls) == 1


def test_manual_stop_pressed_right_before_the_request_wins(cfg, graph, monkeypatch):
    real_build = gate_module.build_template_payload

    def build_then_stop(cfg_row, lead, kind):
        # The admin switches the bot off after the checks, before the POST.
        WaqSettings.objects.filter(pk=1).update(enabled=False)
        return real_build(cfg_row, lead, kind)

    monkeypatch.setattr(gate_module, "build_template_payload", build_then_stop)
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None


def test_reminder_window_is_rechecked_by_the_gate(cfg, graph, hour):
    hour["hours"] = [21]
    lead = make_lead(state=WaqLead.STATE_CONFIRMATION_SENT, confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10))
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_OUTSIDE_WINDOW
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.reminder_attempted_at is None  # it can still go out tomorrow morning


def _reminder_lead(phone, payload):
    return make_lead(
        phone=phone,
        payload=payload,
        state=WaqLead.STATE_CONFIRMATION_SENT,
        confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10),
    )


@pytest.fixture()
def now_15_utc(monkeypatch):
    # 15:00 UTC: Dubai 19 (inside 9-20), Almaty 20 (outside), Los Angeles 8 (outside).
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 10, 12, 15, 0, tzinfo=dt_timezone.utc))


def test_gate_reminder_window_follows_the_browser_zone(cfg, graph, now_15_utc):
    # A Russian number (Almaty 20, outside by the number) with a Dubai browser (19): goes out.
    lead = _reminder_lead("+79161234567", {"client_timezone": "Asia/Dubai"})
    assert gate(lead.id, KIND_REMINDER).status == "sent"
    assert len(graph.calls) == 1


def test_gate_reminder_window_closed_by_the_browser_zone(cfg, graph, now_15_utc):
    # A Dubai number (19, inside by the number) with a Los Angeles browser (8): held back.
    lead = _reminder_lead("+971500000000", {"client_timezone": "America/Los_Angeles"})
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_OUTSIDE_WINDOW
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.reminder_attempted_at is None


@pytest.mark.parametrize("payload", [{}, {"client_timezone": "UTC"}, {"client_timezone": "Not/AZone"}])
def test_gate_reminder_without_browser_zone_is_as_before(cfg, graph, now_15_utc, payload):
    lead = _reminder_lead("+79161234567", payload)  # Almaty 20: outside
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_OUTSIDE_WINDOW
    assert graph.calls == []


# ------------------------------------------------- last look right before the POST


def _change_after_the_attempt(monkeypatch, change):
    """Run `change` after the checks of step A, before the request."""
    real_build = gate_module.build_template_payload

    def build_then_change(cfg_row, lead, kind):
        change(lead)
        return real_build(cfg_row, lead, kind)

    monkeypatch.setattr(gate_module, "build_template_payload", build_then_change)


def test_autostop_switched_on_just_before_the_request_wins(cfg, graph, monkeypatch):
    _change_after_the_attempt(monkeypatch, lambda lead: WaqSettings.objects.filter(pk=1).update(autostop_active=True))
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_AUTOSTOP
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "autostop"
    assert lead.confirmation_attempted_at is not None  # the attempt stays recorded
    assert gate(lead.id, KIND_CONFIRMATION).status == "skipped"


def test_opt_out_just_before_the_request_wins(cfg, graph, monkeypatch):
    _change_after_the_attempt(
        monkeypatch, lambda lead: WaqPhone.objects.filter(phone=lead.phone).update(opted_out=True)
    )
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_STOPLIST
    assert graph.calls == []
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None  # nothing went out


@pytest.mark.parametrize("closed", [WaqLead.STATE_STOPPED, WaqLead.STATE_QUALIFIED])
def test_reminder_for_a_lead_closed_just_before_the_request_is_dropped(cfg, graph, monkeypatch, hour, closed):
    _change_after_the_attempt(
        monkeypatch,
        lambda lead: WaqLead.objects.filter(pk=lead.pk).update(state=closed, replied_at=timezone.now()),
    )
    lead = make_lead(state=WaqLead.STATE_CONFIRMATION_SENT, confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10))
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_LEAD_CHANGED
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == closed  # untouched
    assert "reminder not sent: lead_changed" in lead.last_error


# --------------------------------------------- unknown outcome vs definite failure


def test_meta_5xx_leaves_the_outcome_unknown(cfg, graph):
    graph.error = "Service temporarily unavailable"
    graph.status = 503
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == "failed"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_UNKNOWN
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is not None


def test_meta_4xx_is_a_definite_failure(cfg, graph):
    graph.error = "Template does not exist"
    graph.status = 404
    lead = make_lead()
    gate(lead.id, KIND_CONFIRMATION)
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_FAILED
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None


# ------------------------------------------------------------------- reminders off


def test_reminders_are_off_by_default(db):
    assert WaqSettings().reminder_enabled is False


def test_gate_refuses_a_reminder_when_reminders_are_off(cfg, graph, hour):
    cfg.reminder_enabled = False
    cfg.save()
    lead = make_lead(state=WaqLead.STATE_CONFIRMATION_SENT, confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10))
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_REMINDER_DISABLED
    assert graph.calls == []


# ------------------------------------------------------------ per-campaign flows


def _flow_lead(**flow_values):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(**flow_values)
    return flow, make_flow_lead(flow)


def test_flow_lead_empty_project_uses_the_flow_fallback(cfg, graph):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(project_fallback="Flow Project Fallback")
    lead = make_flow_lead(flow, project="")
    assert gate(lead.id, KIND_CONFIRMATION).sent
    params = graph.calls[0]["payload"]["template"]["components"][0]["parameters"]
    assert params == [{"type": "text", "text": "Flow Project Fallback"}]


def test_flow_lead_never_gets_the_global_fallback(cfg, graph):
    import json

    from .conftest import make_flow, make_flow_lead

    flow = make_flow(project_fallback="")
    lead = make_flow_lead(flow, project="")
    # Task 3: instead of going out with an empty {{1}} (or the global
    # fallback) the template is refused as misconfigured.
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MISCONFIGURED
    assert graph.calls == []
    assert "Test Project Fallback" not in json.dumps([call["payload"] for call in graph.calls])


def test_flow_switch_governs_its_lead_not_the_global_one(cfg, graph):
    cfg.enabled = False
    cfg.save()
    _flow, lead = _flow_lead(enabled=True)
    assert gate(lead.id, KIND_CONFIRMATION).sent
    other = make_lead(phone=CUSTOMER_2)
    assert gate(other.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert len(graph.calls) == 1


def test_flow_off_blocks_its_lead_while_the_global_switch_is_on(cfg, graph):
    _flow, lead = _flow_lead(enabled=False)
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "manual_stop"


def test_flow_test_phones_let_only_the_listed_numbers_through(cfg, graph):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(test_phones="+1 555 010 0002\n")
    other = make_flow_lead(flow, phone=CUSTOMER)
    listed = make_flow_lead(flow, phone=CUSTOMER_2)
    assert gate(other.id, KIND_CONFIRMATION).status == gate_module.REASON_TEST_ONLY
    assert graph.calls == []
    other.refresh_from_db()
    assert other.state == WaqLead.STATE_BLOCKED and other.block_reason == "test_only"
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None
    assert gate(listed.id, KIND_CONFIRMATION).sent
    assert graph.calls[0]["payload"]["to"] == CUSTOMER_2.lstrip("+")


def test_global_autostop_also_stops_a_flow_lead(cfg, graph):
    cfg.autostop_active = True
    cfg.save()
    _flow, lead = _flow_lead(enabled=True)
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_AUTOSTOP
    assert graph.calls == []


def test_lead_whose_flow_was_deleted_is_never_sent(cfg, graph):
    # campaign_id kept, flow gone (SET_NULL): never fall back to the global texts.
    lead = make_lead(campaign_id="90000000002")
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []


def test_flow_switched_off_right_before_the_request_wins(cfg, graph, monkeypatch):
    flow, lead = _flow_lead(enabled=True)
    _change_after_the_attempt(monkeypatch, lambda _lead: type(flow).objects.filter(pk=flow.pk).update(enabled=False))
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED


def test_flow_test_phones_set_right_before_the_request_win(cfg, graph, monkeypatch):
    flow, lead = _flow_lead(enabled=True)
    _change_after_the_attempt(
        monkeypatch, lambda _lead: type(flow).objects.filter(pk=flow.pk).update(test_phones=CUSTOMER_2)
    )
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_TEST_ONLY
    assert graph.calls == []
    assert WaqPhone.objects.get(phone=CUSTOMER).last_contacted_at is None


def test_flow_reminder_follows_the_flow_switch(cfg, graph, hour):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(enabled=False)
    lead = make_flow_lead(
        flow,
        state=WaqLead.STATE_CONFIRMATION_SENT,
        confirmation_sent_at=timezone.now() - timedelta(hours=3, minutes=10),
    )
    assert gate(lead.id, KIND_REMINDER).status == gate_module.REASON_MANUAL_STOP
    assert graph.calls == []


# ------------------------------------------- "the template became MARKETING" guard


def test_category_update_webhook_on_the_local_copy_makes_the_gate_refuse(cfg, graph, sender):
    """The guard works once the sender's WABA has a local copy of the template:
    Meta's template_category_update then flips it and the gate refuses."""
    from separator.waba import utils as waba_utils

    Template.objects.create(
        id="tpl-3", waba=sender.waba, name="request_details_offer", lang="en", category="UTILITY", status="APPROVED"
    )
    entry = {
        "id": sender.waba.waba_id,
        "changes": [
            {
                "field": "template_category_update",
                "value": {
                    "message_template_id": "tpl-3",
                    "message_template_name": "request_details_offer",
                    "message_template_language": "en",
                    "previous_category": "UTILITY",
                    "new_category": "MARKETING",
                },
            }
        ],
    }
    waba_utils.template_category_update(entry)
    lead = make_lead()
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_MISCONFIGURED
    assert graph.calls == []


@pytest.mark.parametrize("junk", ["n/a", "   ", "TBD\nnone"])
def test_flow_test_phones_without_a_single_number_send_to_nobody(cfg, graph, junk):
    _flow, lead = _flow_lead(enabled=True, test_phones=junk)
    assert gate(lead.id, KIND_CONFIRMATION).status == gate_module.REASON_TEST_ONLY
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "test_only"


def test_flow_with_empty_test_phones_has_no_test_restriction(cfg, graph):
    _flow, lead = _flow_lead(enabled=True, test_phones="")
    assert gate(lead.id, KIND_CONFIRMATION).sent
