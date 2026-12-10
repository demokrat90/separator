"""run_schedule(): reminder timing, local window, no repeats, no-answer marking."""

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import pytest
from django.utils import timezone

from separator.waq import localtime, tasks
from separator.waq.models import WaqEvent, WaqLead

from .conftest import make_lead

pytestmark = pytest.mark.django_db


def sent_lead(minutes_ago, **overrides):
    values = {
        "state": WaqLead.STATE_CONFIRMATION_SENT,
        "confirmation_sent_at": timezone.now() - timedelta(minutes=minutes_ago),
    }
    values.update(overrides)
    return make_lead(**values)


def test_reminder_after_180_minutes_inside_the_window(cfg, graph, hour):
    lead = sent_lead(181)
    result = tasks.run_schedule()
    assert result["sent"] == 1
    assert graph.calls[0]["payload"]["template"]["name"] == "request_reminder"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_REMINDER_SENT


def test_no_reminder_before_180_minutes(cfg, graph, hour):
    sent_lead(179)
    tasks.run_schedule()
    assert graph.calls == []


@pytest.mark.parametrize("local", [8, 20, 23, 0])
def test_no_reminder_outside_9_to_20(cfg, graph, hour, local):
    hour["hours"] = [local]
    sent_lead(200)
    assert tasks.run_schedule()["outside_window"] == 1
    assert graph.calls == []


@pytest.mark.parametrize("local", [9, 19])
def test_window_edges_are_inside(cfg, graph, hour, local):
    hour["hours"] = [local]
    sent_lead(200)
    tasks.run_schedule()
    assert len(graph.calls) == 1


def test_reminder_is_never_repeated(cfg, graph, hour):
    sent_lead(200)
    tasks.run_schedule()
    tasks.run_schedule()
    assert len(graph.calls) == 1


def test_replied_lead_gets_no_reminder(cfg, graph, hour):
    sent_lead(200, state=WaqLead.STATE_QUALIFIED, replied_at=timezone.now())
    tasks.run_schedule()
    assert graph.calls == []


def test_reminder_respects_the_manual_stop(cfg, graph, hour):
    cfg.enabled = False
    cfg.save()
    lead = sent_lead(200)
    tasks.run_schedule()
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


def test_failed_reminder_keeps_waiting_and_is_not_retried(cfg, graph, hour):
    graph.error = "temporary failure"
    lead = sent_lead(200)
    tasks.run_schedule()
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT  # the reply is still awaited
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_SEND_ERROR).count() == 1
    graph.error = None
    tasks.run_schedule()
    assert len(graph.calls) == 1  # never retried


def test_no_answer_after_24_hours(cfg, graph, hour):
    first = sent_lead(24 * 60 + 1)
    second = sent_lead(25 * 60, state=WaqLead.STATE_REMINDER_SENT, reminder_sent_at=timezone.now())
    fresh = sent_lead(23 * 60)
    assert tasks.run_schedule()["no_answer"] == 2
    for lead in (first, second):
        lead.refresh_from_db()
        assert lead.state == WaqLead.STATE_NO_ANSWER
    fresh.refresh_from_db()
    assert fresh.state != WaqLead.STATE_NO_ANSWER


def test_local_time_zone_from_the_number():
    assert str(localtime.lead_timezone("+971500000000")) == "Asia/Dubai"
    assert str(localtime.lead_timezone("+12125550100")).startswith("America/")
    # Unknown or unparseable -> Dubai.
    assert str(localtime.lead_timezone("+15550100001")) == "Asia/Dubai"
    assert str(localtime.lead_timezone("garbage")) == "Asia/Dubai"


def test_local_hour_uses_the_zone():
    noon_utc = datetime(2026, 10, 12, 12, 0, tzinfo=dt_timezone.utc)
    assert localtime.local_hour("+971500000000", noon_utc) == 16


def test_window_closing_during_the_run_stops_the_reminder(cfg, graph, hour):
    # 19:59 when the scheduler looks, 20:00 when the gate is about to send.
    hour["hours"] = [19, 20]
    lead = sent_lead(200)
    assert tasks.run_schedule().get("outside_window") == 1
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


@pytest.mark.parametrize("label_message", ["who", "company", "media", "sticker", "unclassified"])
def test_any_answer_cancels_the_reminder_and_no_answer(cfg, graph, hour, monkeypatch, settings, label_message):
    from separator.waq import classify

    settings.ANTHROPIC_API_KEY = ""
    monkeypatch.setattr(tasks, "_timeline_comment", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "_show_in_open_line", lambda *a, **kw: None)
    monkeypatch.setattr(tasks.alerts, "send_alert", lambda text: True)
    if label_message in ("who", "company"):
        label = classify.WHO if label_message == "who" else classify.COMPANY
        monkeypatch.setattr(classify, "classify_text", lambda text, project: label)
    message = {
        "who": {"id": "wamid.W", "type": "text", "text": "who is this"},
        "company": {"id": "wamid.C", "type": "text", "text": "which company"},
        "media": {"id": "wamid.M", "type": "audio"},
        "sticker": {"id": "wamid.S", "type": "sticker"},
        "unclassified": {"id": "wamid.U", "type": "text", "text": "hm"},
    }[label_message]
    lead = sent_lead(200)
    tasks.process_reply(lead.id, message)
    lead.refresh_from_db()
    assert lead.replied_at is not None
    graph.calls.clear()
    tasks.run_schedule()
    assert [c for c in graph.calls if c["payload"]["type"] == "template"] == []
    old = sent_lead(25 * 60, phone="+15550100009")
    tasks.process_reply(old.id, {**message, "id": message["id"] + "-old"})
    tasks.run_schedule()
    old.refresh_from_db()
    assert old.state != WaqLead.STATE_NO_ANSWER


def test_reminders_off_send_nothing_but_no_answer_still_works(cfg, graph, hour):
    cfg.reminder_enabled = False
    cfg.save()
    due = sent_lead(200)
    old = sent_lead(25 * 60, phone="+15550100008")
    result = tasks.run_schedule()
    assert result["no_answer"] == 1
    assert result["reminders"] == "disabled"  # the scheduler does not even ask the gate
    assert graph.calls == []
    due.refresh_from_db()
    old.refresh_from_db()
    assert due.state == WaqLead.STATE_CONFIRMATION_SENT
    assert old.state == WaqLead.STATE_NO_ANSWER


def test_no_late_reminder_after_its_time_frame(cfg, graph, hour):
    # The evening window closed at 3 h; by the next morning it is too late.
    sent_lead(5 * 60)
    tasks.run_schedule()
    assert graph.calls == []


def test_unknown_outcome_lead_ends_as_no_answer(cfg, graph, hour):
    lead = make_lead(
        state=WaqLead.STATE_CONFIRMATION_UNKNOWN,
        confirmation_attempted_at=timezone.now() - timedelta(hours=25),
    )
    tasks.run_schedule()
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER


def test_flow_lead_silence_ends_as_no_answer_without_any_message(cfg, graph, hour):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(reply_qual="FLOW-QUAL")
    lead = make_flow_lead(
        flow,
        state=WaqLead.STATE_CONFIRMATION_SENT,
        confirmation_sent_at=timezone.now() - timedelta(hours=25),
    )
    assert tasks.run_schedule()["no_answer"] == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER
    assert graph.calls == []


def test_flow_reminder_is_not_sent_while_the_flow_is_off(cfg, graph, hour):
    from .conftest import make_flow, make_flow_lead

    flow = make_flow(enabled=False)
    lead = make_flow_lead(
        flow,
        state=WaqLead.STATE_CONFIRMATION_SENT,
        confirmation_sent_at=timezone.now() - timedelta(minutes=181),
    )
    assert tasks.run_schedule().get("manual_stop") == 1
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


# ------------------------------------------- the window by the browser's zone

# 15:00 UTC: Dubai 19 (inside 9-20), Almaty (first zone of a Russian number) 20
# (outside), New York 11 (inside), Los Angeles 8 (outside).
NOW_15_UTC = datetime(2026, 10, 12, 15, 0, tzinfo=dt_timezone.utc)
RU_PHONE = "+79161234567"
AE_PHONE = "+971500000000"
US_PHONE = "+12125550100"


def test_window_follows_the_browser_zone_not_the_number():
    # The number is Dubai (19, inside), the browser is Los Angeles (8, outside).
    payload = {"client_timezone": "America/Los_Angeles"}
    assert localtime.local_hour(AE_PHONE, NOW_15_UTC, payload) == 8
    assert localtime.in_window(AE_PHONE, 9, 20, NOW_15_UTC) is True
    assert localtime.in_window(AE_PHONE, 9, 20, NOW_15_UTC, payload=payload) is False
    # And the other way round: a Russian number (Almaty 20, outside), browser Dubai (19, inside).
    assert localtime.in_window(RU_PHONE, 9, 20, NOW_15_UTC) is False
    assert localtime.in_window(RU_PHONE, 9, 20, NOW_15_UTC, payload={"client_timezone": "Asia/Dubai"}) is True
    # The number is New York (11, inside), the browser is Los Angeles (8, outside).
    assert localtime.in_window(US_PHONE, 9, 20, NOW_15_UTC, payload=payload) is False


@pytest.mark.parametrize("phone", [AE_PHONE, RU_PHONE, US_PHONE, "garbage"])
@pytest.mark.parametrize(
    "payload",
    [
        None,
        "client_timezone",
        ["client_timezone", "Asia/Dubai"],
        123,
        {},
        {"other": "Asia/Dubai"},
        {"client_timezone": None},
        {"client_timezone": "UTC"},
        {"client_timezone": "Etc/GMT+3"},
        {"client_timezone": "Not/AZone"},
        {"client_timezone": 123},
        {"client_timezone": ""},
        {"client_timezone": "   "},
    ],
)
@pytest.mark.parametrize("hour_utc", range(0, 24, 3))
def test_unusable_browser_zone_changes_nothing(phone, payload, hour_utc):
    now = NOW_15_UTC.replace(hour=hour_utc)
    assert localtime.local_hour(phone, now, payload) == localtime.local_hour(phone, now)
    assert localtime.in_window(phone, 9, 20, now, payload=payload) == localtime.in_window(phone, 9, 20, now)


@pytest.fixture()
def fixed_now(monkeypatch):
    monkeypatch.setattr(timezone, "now", lambda: NOW_15_UTC)
    return NOW_15_UTC


def test_reminder_goes_out_by_the_browser_zone(cfg, graph, fixed_now):
    # Russian number: Almaty 20 would be outside; the browser says Dubai, 19.
    lead = sent_lead(200, phone=RU_PHONE, payload={"client_timezone": "Asia/Dubai"})
    result = tasks.run_schedule()
    assert result["sent"] == 1
    assert len(graph.calls) == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_REMINDER_SENT


def test_reminder_waits_by_the_browser_zone(cfg, graph, fixed_now):
    # Dubai number would be inside (19); the browser says Los Angeles, 8.
    lead = sent_lead(200, phone=AE_PHONE, payload={"client_timezone": "America/Los_Angeles"})
    assert tasks.run_schedule()["outside_window"] == 1
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


def test_reminder_without_browser_zone_is_as_before(cfg, graph, fixed_now):
    # The same Russian number, no client_timezone (or an unusable one): Almaty 20, outside.
    sent_lead(200, phone=RU_PHONE)
    sent_lead(200, phone=RU_PHONE, payload={"client_timezone": "UTC"})
    assert tasks.run_schedule()["outside_window"] == 2
    assert graph.calls == []
