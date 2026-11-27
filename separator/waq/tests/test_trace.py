"""Trace lines: one Telegram line per bot action on a flow lead, while the
flow's trace_until is in the future (a safety net for the first days)."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from separator.bitrix.models import Bitrix, Connector, Line
from separator.waq import alerts, hooks, tasks, trace
from separator.waq import gate as gate_module
from separator.waq.gate import KIND_CONFIRMATION, gate
from separator.waq.models import WaqFlow, WaqLead, WaqPhone, WaqSettings

from .conftest import CUSTOMER, CUSTOMER_2, make_flow, make_lead
from .test_api import BODY, SECRET, post, sign

pytestmark = pytest.mark.django_db

FLOW_CHAT = "-100222"
CAMPAIGN = "90000000001"


@pytest.fixture(autouse=True)
def _site_secret(settings):
    settings.WAQ_HMAC_SECRET = SECRET


@pytest.fixture()
def env(cfg, graph, monkeypatch):
    """A Bitrix line on a portal (for the deal link), the queue replaced by an
    inline call of the task, recorded Telegram sends and Bitrix calls."""
    portal = Bitrix.objects.create(domain="portal.example.test", member_id="test-member")
    connector = Connector.objects.create(service="waba", code="test-connector")
    line = Line.objects.create(line_id="7", connector=connector, portal=portal)
    cfg.phone.line = line
    cfg.phone.save()

    telegram = []
    bitrix = []
    queued_tasks = []
    monkeypatch.setattr(
        alerts, "send_to_chat", lambda text, chat_id=None, **kw: telegram.append((text, chat_id)) or True
    )
    from separator.bitrix import crest

    monkeypatch.setattr(crest, "call_method", lambda app, method, data=None, **kw: bitrix.append(method) or {})

    def publish(task, args):
        queued_tasks.append((task, args))
        task(*args)

    monkeypatch.setattr(hooks, "publish", publish)
    monkeypatch.setattr(tasks.send_confirmation, "apply_async", lambda *a, **kw: None)
    return SimpleNamespace(graph=graph, telegram=telegram, bitrix=bitrix, queued=queued_tasks)


def trace_flow(**overrides):
    values = {
        "campaign_id": CAMPAIGN,
        "notify_telegram": True,
        "notify_telegram_chat_id": FLOW_CHAT,
        "trace_until": timezone.now() + timedelta(days=3),
        "project_fallback": "Flow Fallback",
    }
    values.update(overrides)
    return make_flow(**values)


def flow_lead(flow, **overrides):
    return make_lead(campaign_id=flow.campaign_id, flow=flow, **overrides)


def link(lead):
    return f"Сделка {lead.deal_id}: https://portal.example.test/crm/deal/details/{lead.deal_id}/"


def run_gate(lead, capture):
    with capture(execute=True):
        return gate(lead.id, KIND_CONFIRMATION)


def texts(env):
    return [text for text, chat in env.telegram]


# ---------------------------------------------------------------- the gate


def test_sent_template_line_with_the_deal_link(env, django_capture_on_commit_callbacks):
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    assert env.telegram == [(f"шаблон отправлен · Test Project\n{link(lead)}", FLOW_CHAT)]


def test_sent_line_uses_the_flow_fallback_project(env, django_capture_on_commit_callbacks):
    lead = flow_lead(trace_flow(), project="")
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    assert texts(env) == [f"шаблон отправлен · Flow Fallback\n{link(lead)}"]


def test_the_line_is_queued_only_after_commit_and_after_the_post(env, django_capture_on_commit_callbacks):
    lead = flow_lead(trace_flow())
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        assert gate(lead.id, KIND_CONFIRMATION).sent
    assert env.queued == [] and env.telegram == []
    assert len(env.graph.calls) == 1
    for callback in callbacks:
        callback()
    assert len(env.queued) == 1 and len(env.telegram) == 1


def _stale(lead, cfg):
    WaqLead.objects.filter(pk=lead.pk).update(received_at=timezone.now() - timedelta(minutes=31))


def _autostop(lead, cfg):
    WaqSettings.objects.filter(pk=1).update(autostop_active=True)


def _stoplist(lead, cfg):
    WaqPhone.objects.create(phone=lead.phone, opted_out=True, opted_out_at=timezone.now())


def _contacted(lead, cfg):
    WaqPhone.objects.create(phone=lead.phone, last_contacted_at=timezone.now() - timedelta(days=3))


def _cap(lead, cfg):
    WaqSettings.objects.filter(pk=1).update(hourly_cap=0)


def _misconfigured(lead, cfg):
    WaqSettings.objects.filter(pk=1).update(template_confirmation="")


def _manual_stop(lead, cfg):
    WaqFlow.objects.filter(pk=lead.flow_id).update(enabled=False)


def _test_only(lead, cfg):
    WaqFlow.objects.filter(pk=lead.flow_id).update(test_phones=CUSTOMER_2)


@pytest.mark.parametrize(
    "prepare, expected",
    [
        (_stale, "шаблон не отправлен · заявка старше 30 минут"),
        (_manual_stop, "шаблон не отправлен · поток выключен"),
        (_test_only, "шаблон не отправлен · номер не в тестовом списке"),
        (_autostop, "шаблон не отправлен · автостоп"),
        (_stoplist, "шаблон не отправлен · номер в стоп-листе"),
        (_contacted, "шаблон не отправлен · этому номеру уже писали за 30 дней"),
        (_cap, "отправка отложена · лимит отправок"),
        (_misconfigured, "шаблон не отправлен · ошибка настроек"),
    ],
)
def test_every_gate_refusal_has_its_line(env, cfg, django_capture_on_commit_callbacks, prepare, expected):
    lead = flow_lead(trace_flow())
    prepare(lead, cfg)
    assert not run_gate(lead, django_capture_on_commit_callbacks).sent
    assert env.graph.calls == []
    assert env.telegram == [(f"{expected}\n{link(lead)}", FLOW_CHAT)]


def test_refusal_right_before_the_request_has_its_line(env, monkeypatch, django_capture_on_commit_callbacks):
    lead = flow_lead(trace_flow())
    real_build = gate_module.build_template_payload

    def build_then_stop(cfg_row, row, kind):
        WaqFlow.objects.filter(pk=row.flow_id).update(enabled=False)
        return real_build(cfg_row, row, kind)

    monkeypatch.setattr(gate_module, "build_template_payload", build_then_stop)
    assert run_gate(lead, django_capture_on_commit_callbacks).status == gate_module.REASON_MANUAL_STOP
    assert texts(env) == [f"шаблон не отправлен · поток выключен\n{link(lead)}"]


def test_an_unknown_gate_reason_is_shown_as_its_code(env, django_capture_on_commit_callbacks):
    assert trace.reason_text("lead_changed") == "lead_changed"


def test_graph_rejection_line(env, django_capture_on_commit_callbacks):
    env.graph.error = "Template does not exist"
    env.graph.status = 404
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).status == "failed"
    assert texts(env) == [f"шаблон не отправлен · ошибка отправки\n{link(lead)}"]


@pytest.mark.parametrize("status", [500, 503])
def test_unconfirmed_send_line_for_a_5xx(env, django_capture_on_commit_callbacks, status):
    env.graph.error = "Service temporarily unavailable"
    env.graph.status = status
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).status == "failed"
    assert texts(env) == [f"отправка не подтверждена\n{link(lead)}"]


def test_unconfirmed_send_line_for_a_response_without_an_id(env, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr(gate_module, "post_message", lambda sender, payload: {})
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).status == "failed"
    assert texts(env) == [f"отправка не подтверждена\n{link(lead)}"]


# ------------------------------------------------------------- no line at all


def _past(flow):
    flow.trace_until = timezone.now() - timedelta(minutes=1)


def _empty(flow):
    flow.trace_until = None


def _no_chat(flow):
    flow.notify_telegram_chat_id = ""


def _blank_chat(flow):
    flow.notify_telegram_chat_id = "  "


def _no_telegram(flow):
    flow.notify_telegram = False


@pytest.mark.parametrize("change", [_past, _empty, _no_chat, _blank_chat, _no_telegram])
def test_no_line_when_the_flow_does_not_ask_for_it(env, django_capture_on_commit_callbacks, change):
    flow = trace_flow()
    change(flow)
    flow.save()
    lead = flow_lead(flow)
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    flow.enabled = False
    flow.save()
    refused = flow_lead(flow, phone=CUSTOMER_2)
    assert not run_gate(refused, django_capture_on_commit_callbacks).sent
    assert env.queued == [] and env.telegram == []


def test_no_line_for_a_lead_without_a_flow(env, django_capture_on_commit_callbacks):
    lead = make_lead()
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    refused = make_lead(phone=CUSTOMER_2, received_at=timezone.now() - timedelta(minutes=40))
    assert not run_gate(refused, django_capture_on_commit_callbacks).sent
    assert env.queued == [] and env.telegram == []


def test_the_line_is_never_sent_to_bitrix_or_the_alert_chat(env, cfg, django_capture_on_commit_callbacks):
    cfg.alert_chat_id = "-100111"
    cfg.save()
    flow = trace_flow(notify_bitrix_user_id=55)
    lead = flow_lead(flow)
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    assert env.bitrix == []
    assert [chat for _, chat in env.telegram] == [FLOW_CHAT]


def test_the_line_has_neither_the_name_nor_the_number(env, django_capture_on_commit_callbacks):
    lead = flow_lead(trace_flow(), name="Zed Unusualname")
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    shown = texts(env)[0]
    assert "Zed Unusualname" not in shown
    assert CUSTOMER not in shown and CUSTOMER.lstrip("+") not in shown


def test_expiry_between_queueing_and_sending_drops_the_line(env, django_capture_on_commit_callbacks):
    flow = trace_flow()
    lead = flow_lead(flow)
    tasks.deliver_trace(lead.id, "шаблон отправлен · Test Project")
    assert len(env.telegram) == 1
    WaqFlow.objects.filter(pk=flow.pk).update(trace_until=timezone.now() - timedelta(seconds=1))
    tasks.deliver_trace(lead.id, "шаблон отправлен · Test Project")
    assert len(env.telegram) == 1


# ------------------------------------------------ failures never reach the caller


def test_a_telegram_error_changes_nothing_in_the_gate(env, monkeypatch, django_capture_on_commit_callbacks):
    def boom(text, chat_id=None, **kw):
        raise RuntimeError("telegram down, token 123:SECRET")

    monkeypatch.setattr(alerts, "send_to_chat", boom)
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT and lead.confirmation_wamid


def test_telegram_refusal_changes_nothing_in_the_gate(env, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr(alerts, "send_to_chat", lambda text, chat_id=None, **kw: False)
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).sent


def test_a_broker_error_changes_nothing_in_the_gate(env, monkeypatch, caplog, django_capture_on_commit_callbacks):
    def broker_down(task, args):
        raise ConnectionError("redis://:SECRETPASS@host down")

    monkeypatch.setattr(hooks, "publish", broker_down)
    lead = flow_lead(trace_flow())
    assert run_gate(lead, django_capture_on_commit_callbacks).sent
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert "SECRETPASS" not in caplog.text


def test_a_broker_error_on_a_refusal_keeps_the_result(env, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr(hooks, "publish", lambda task, args: (_ for _ in ()).throw(ConnectionError("down")))
    lead = flow_lead(trace_flow(enabled=False))
    assert run_gate(lead, django_capture_on_commit_callbacks).status == gate_module.REASON_MANUAL_STOP
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED


# ---------------------------------------------------------------- the receiver


def site_body(**extra):
    body = dict(BODY, campaign_id=CAMPAIGN)
    body.update(extra)
    return body


def receive(client, capture, body):
    with capture(execute=True):
        return post(client, body)


def test_blocked_by_the_flow_switch_has_a_line(env, client, django_capture_on_commit_callbacks):
    trace_flow(enabled=False)
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.json() == {"status": "blocked", "reason": "manual_stop"}
    lead = WaqLead.objects.get(deal_id=BODY["deal_id"])
    assert env.telegram == [(f"заявка не принята ботом · поток выключен\n{link(lead)}", FLOW_CHAT)]


def test_blocked_by_the_test_list_has_a_line(env, client, django_capture_on_commit_callbacks):
    trace_flow(test_phones=CUSTOMER_2)
    receive(client, django_capture_on_commit_callbacks, site_body())
    assert texts(env)[0].startswith("заявка не принята ботом · номер не в тестовом списке\n")


@pytest.mark.parametrize(
    "reason, shown",
    [
        ("invalid_phone", "неверный номер"),
        ("not_mobile", "не мобильный номер"),
        ("no_behavior", "нет поведения на сайте"),
        ("spam_neighbour", "похоже на спам"),
        ("duplicate_1h", "повтор за час"),
        ("some_new_reason", "some_new_reason"),
    ],
)
def test_blocked_by_the_site_reason_has_a_line(env, client, django_capture_on_commit_callbacks, reason, shown):
    trace_flow(enabled=True)
    body = site_body(wa_allowed=False, wa_reason=reason)
    response = receive(client, django_capture_on_commit_callbacks, body)
    assert response.json() == {"status": "blocked", "reason": reason}
    assert texts(env)[0].startswith(f"заявка не принята ботом · {shown}\n")


def test_an_accepted_lead_has_no_receiver_line(env, client, django_capture_on_commit_callbacks):
    trace_flow(enabled=True)
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.json() == {"status": "queued"}
    assert env.telegram == [] and env.queued == []


def test_a_duplicate_has_no_line(env, client, django_capture_on_commit_callbacks):
    trace_flow(enabled=False)
    receive(client, django_capture_on_commit_callbacks, site_body())
    assert len(env.telegram) == 1
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.json() == {"status": "duplicate"}
    assert len(env.telegram) == 1


def test_a_lead_without_a_flow_has_no_receiver_line(env, client, django_capture_on_commit_callbacks):
    WaqSettings.objects.filter(pk=1).update(enabled=False)
    response = receive(client, django_capture_on_commit_callbacks, dict(BODY))
    assert response.json() == {"status": "blocked", "reason": "manual_stop"}
    assert env.telegram == [] and env.queued == []


def test_an_unknown_campaign_has_no_line(env, client, django_capture_on_commit_callbacks):
    trace_flow()
    response = receive(client, django_capture_on_commit_callbacks, site_body(campaign_id="12345"))
    assert response.json() == {"status": "blocked", "reason": "unknown_campaign"}
    assert env.telegram == []


@pytest.mark.parametrize("change", [_past, _empty, _no_chat, _no_telegram])
def test_no_receiver_line_when_the_flow_does_not_ask_for_it(env, client, django_capture_on_commit_callbacks, change):
    flow = trace_flow(enabled=False)
    change(flow)
    flow.save()
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.json()["status"] == "blocked"
    assert env.telegram == [] and env.queued == []


def test_the_receiver_line_has_neither_the_name_nor_the_number(env, client, django_capture_on_commit_callbacks):
    trace_flow(enabled=False)
    receive(client, django_capture_on_commit_callbacks, site_body(name="Zed Unusualname"))
    shown = texts(env)[0]
    assert "Zed Unusualname" not in shown and "555" not in shown.split("Сделка")[0]


def test_a_broker_error_does_not_change_the_receiver_answer(env, client, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr(hooks, "publish", lambda task, args: (_ for _ in ()).throw(ConnectionError("down")))
    trace_flow(enabled=False)
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "manual_stop"}
    assert WaqLead.objects.filter(deal_id=BODY["deal_id"]).exists()


def test_a_telegram_error_does_not_change_the_receiver_answer(env, client, monkeypatch, django_capture_on_commit_callbacks):
    def boom(text, chat_id=None, **kw):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(alerts, "send_to_chat", boom)
    trace_flow(enabled=False)
    response = receive(client, django_capture_on_commit_callbacks, site_body())
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "manual_stop"}


def test_the_receiver_line_waits_for_the_commit(env, client, django_capture_on_commit_callbacks):
    trace_flow(enabled=False)
    with django_capture_on_commit_callbacks(execute=False):
        post(client, site_body())
    assert env.queued == [] and env.telegram == []


# ------------------------------------------------------------------- the field


def test_trace_until_is_optional_and_has_the_agreed_help_text():
    field = WaqFlow._meta.get_field("trace_until")
    assert field.null and field.blank
    assert field.help_text == (
        "Пока не наступила эта дата, по каждой заявке потока в Telegram-чат потока уходит "
        "строка о действии бота. Пусто — выключено"
    )
    assert make_flow().trace_until is None
    assert json.dumps(trace.REASONS, ensure_ascii=False)


# --- review fixes (Codex, trace diff) ---------------------------------------


def test_trace_task_runs_outside_the_waq_queue():
    from separator.waq import tasks as waq_tasks

    assert waq_tasks.deliver_trace.queue == "default"
    assert waq_tasks.deliver_trace.queue != waq_tasks.QUEUE


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("no_behavior,spam_neighbour", "нет поведения на сайте, похоже на спам"),
        ("not_mobile, not_mobile", "не мобильный номер"),
        ("lead_changed", "lead_changed"),
        ("John Smith +971501234567", "неизвестная причина"),
        ("call me at a@b.com", "неизвестная причина"),
        ("", ""),
        (None, ""),
    ],
)
def test_reason_text_never_shows_free_text(raw, expected):
    from separator.waq import trace

    assert trace.reason_text(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Hawana Salalah", "Hawana Salalah"),
        ("  Jebel Sifah ", "Jebel Sifah"),
        ("Villa 12", ""),
        ("John +971501234567", ""),
        ("x@y.z", ""),
        ("A" * 81, ""),
        ("", ""),
    ],
)
def test_project_text_drops_values_that_could_carry_customer_data(raw, expected):
    from separator.waq import trace

    assert trace.project_text(raw) == expected
