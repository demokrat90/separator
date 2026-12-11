"""Delivery statuses of the confirmation (Meta `statuses` webhook), the 2 h
"not delivered yet" notice, the 24 h silence comment and the notifications of a
flow (Bitrix im.notify + Telegram), including the customer's question."""

import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from separator.bitrix.models import Bitrix, Connector, Line
from separator.waba import utils as waba_utils
from separator.waq import alerts, classify, hooks, notify, tasks
from separator.waq.gate import KIND_CONFIRMATION, REASON_MISCONFIGURED, gate
from separator.waq.models import WaqEvent, WaqLead, WaqSettings

from .conftest import CUSTOMER, make_flow, make_lead

pytestmark = pytest.mark.django_db

CONF_WAMID = "wamid.CONF1"
QUESTION = "Is there a payment plan for the three bedroom villa?"
FLOW_CHAT = "-100222"


@pytest.fixture()
def env(cfg, graph, alerts_sent, monkeypatch):
    """A Bitrix line on a portal, recorded Bitrix calls and Telegram notifications."""
    portal = Bitrix.objects.create(domain="portal.example.test", member_id="test-member")
    connector = Connector.objects.create(service="waba", code="test-connector")
    line = Line.objects.create(line_id="7", connector=connector, portal=portal)
    cfg.phone.line = line
    cfg.phone.save()
    cfg.alert_chat_id = "-100111"
    cfg.save()

    bitrix_calls = []
    telegram = []
    monkeypatch.setattr(tasks, "_app_instance", lambda cfg: SimpleNamespace(id="app-instance-1"))
    from separator.bitrix import crest
    from separator.bitrix import tasks as bitrix_tasks

    def fake_call_method(app, method, data=None, **kw):
        bitrix_calls.append((method, data))
        if method == "crm.deal.get":
            # A deal with a contact (the flow's responsible is put on it too).
            return {"result": {"CONTACT_ID": "501"}}
        return {"result": True}

    monkeypatch.setattr(crest, "call_method", fake_call_method)
    monkeypatch.setattr(bitrix_tasks.send_messages, "apply_async", lambda *a, **kw: None)
    monkeypatch.setattr(
        alerts, "send_to_chat", lambda text, chat_id=None, **kw: telegram.append((text, chat_id)) or True
    )
    return SimpleNamespace(cfg=cfg, graph=graph, alerts=alerts_sent, bitrix=bitrix_calls, telegram=telegram)


def flow_with_notify(**overrides):
    values = {
        "reply_qual": "FLOW-QUAL",
        "reply_qual_question": "FLOW-QUESTION",
        "qualified_stage_id": "C5:FLOW_STAGE",
        "responsible_user_id": 88,
        "notify_bitrix_user_id": 55,
        "notify_telegram": True,
        # Review fix 3: a flow's Telegram goes only to its own chat.
        "notify_telegram_chat_id": FLOW_CHAT,
    }
    values.update(overrides)
    return make_flow(**values)


def sent_lead(flow=None, minutes_ago=10, **overrides):
    values = {
        "state": WaqLead.STATE_CONFIRMATION_SENT,
        "confirmation_attempted_at": timezone.now() - timedelta(minutes=minutes_ago),
        "confirmation_sent_at": timezone.now() - timedelta(minutes=minutes_ago),
        "confirmation_wamid": CONF_WAMID,
    }
    if flow is not None:
        values.update(campaign_id=flow.campaign_id, flow=flow)
    values.update(overrides)
    return make_lead(**values)


def status(status_name, wamid=CONF_WAMID, code=None, title="Message undeliverable"):
    """A status as slimmed by the hook."""
    return {
        "id": wamid,
        "status": status_name,
        "timestamp": "1791800000",
        "error_code": code,
        "error_title": title if code else None,
    }


def comments(env):
    return [data["fields"]["COMMENT"] for method, data in env.bitrix if method == "crm.timeline.comment.add"]


def notifications(env):
    return [data for method, data in env.bitrix if method == "im.notify.system.add"]


def deal_url(lead):
    return f"https://portal.example.test/crm/deal/details/{lead.deal_id}/"


# ------------------------------------------------------------------------ the hook


def status_value(*items):
    return {
        "messaging_product": "whatsapp",
        "metadata": {"display_phone_number": "15550100000", "phone_number_id": "test-phone-id-1"},
        "statuses": list(items),
    }


def raw_status(wamid, status_name, code=None):
    item = {
        "id": wamid,
        "status": status_name,
        "timestamp": "1791800000",
        "recipient_id": CUSTOMER.lstrip("+"),
        "conversation": {"id": "test-conversation"},
    }
    if code:
        item["errors"] = [
            {
                "code": code,
                "title": "Message undeliverable",
                "message": "Message undeliverable",
                "error_data": {"details": "Test details"},
            }
        ]
    return item


@pytest.fixture()
def queued_statuses(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks.process_status, "apply_async", lambda *a, **kw: calls.append(kw))
    return calls


def test_status_hook_queues_only_the_confirmation_of_a_lead(cfg, queued_statuses):
    lead = sent_lead()
    value = status_value(
        raw_status(CONF_WAMID, "failed", code=131026),
        raw_status("wamid.SOMEONE-ELSE", "delivered"),  # a bot reply, a broker's message...
    )
    assert hooks.handle_status_value(value, cfg.phone) == ["queued", "not ours"]
    assert len(queued_statuses) == 1
    kwargs = queued_statuses[0]
    assert kwargs["retry"] is False and kwargs["connection"] is not None
    assert kwargs["args"] == [
        lead.id,
        {
            "id": CONF_WAMID,
            "status": "failed",
            "timestamp": "1791800000",
            "error_code": 131026,
            "error_title": "Message undeliverable",
        },
    ]
    # The customer's number never travels into the task.
    assert CUSTOMER.lstrip("+") not in json.dumps(kwargs["args"])


def test_status_hook_ignores_a_value_without_statuses_and_unknown_statuses(cfg, queued_statuses):
    sent_lead()
    assert hooks.handle_status_value({"messages": [{"id": "x"}]}, cfg.phone) == []
    assert hooks.handle_status_value(status_value(raw_status(CONF_WAMID, "deleted")), cfg.phone) == []
    assert queued_statuses == []


def test_status_hook_never_raises(cfg, monkeypatch):
    sent_lead()

    def boom(*args, **kwargs):
        raise RuntimeError("database is gone")

    monkeypatch.setattr(WaqLead.objects, "filter", boom)
    assert hooks.handle_status_value(status_value(raw_status(CONF_WAMID, "sent")), cfg.phone) == ["error"]


def test_status_hook_survives_a_broker_failure(cfg, monkeypatch):
    sent_lead()

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.process_status, "apply_async", broker_down)
    assert hooks.handle_status_value(status_value(raw_status(CONF_WAMID, "sent")), cfg.phone) == ["error"]


def _webhook(field, value, waba_id="test-waba-1"):
    return json.dumps(
        {"object": "whatsapp_business_account", "entry": [{"id": waba_id, "changes": [{"field": field, "value": value}]}]}
    )


@pytest.fixture()
def unsigned(settings, monkeypatch):
    settings.WABA_VERIFY_SIGNATURE = False
    from separator.attribution import tasks as attribution_tasks

    monkeypatch.setattr(attribution_tasks.resolve, "delay", lambda *a, **kw: None)


def test_status_webhook_reaches_the_waq_hook_and_the_bitrix_path_goes_on(cfg, unsigned, queued_statuses):
    sent_lead()
    result = waba_utils.event_processing(raw_body=_webhook("messages", status_value(raw_status(CONF_WAMID, "read"))))
    assert len(queued_statuses) == 1
    assert result == "WABA phone is not connected to Bitrix line"


def test_failing_status_hook_does_not_stop_the_bitrix_path(cfg, unsigned, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("waq exploded")

    monkeypatch.setattr(hooks, "handle_status_value", boom)
    result = waba_utils.event_processing(raw_body=_webhook("messages", status_value(raw_status(CONF_WAMID, "read"))))
    assert result == "WABA phone is not connected to Bitrix line"


# ------------------------------------------------------------------ status handling


def test_lead_without_a_flow_only_records_the_statuses(env):
    lead = sent_lead()
    assert tasks.process_status(lead.id, status("sent")) == "sent"
    assert tasks.process_status(lead.id, status("delivered")) == "delivered"
    lead.refresh_from_db()
    assert lead.delivery_status == "delivered"
    assert lead.delivered_at is not None and lead.read_at is None
    assert tasks.process_status(lead.id, status("read")) == "read"
    lead.refresh_from_db()
    assert lead.delivery_status == "read" and lead.read_at is not None
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert env.bitrix == [] and env.telegram == [] and env.alerts == []


def test_failed_status_of_a_lead_without_a_flow_changes_only_the_fields(env):
    lead = sent_lead()
    assert tasks.process_status(lead.id, status("failed", code=131026)) == "failed"
    lead.refresh_from_db()
    assert lead.delivery_status == "failed"
    assert lead.delivery_error_code == "131026"
    assert lead.delivery_error_title == "Message undeliverable"
    assert lead.failed_at is not None
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT  # as before the statuses existed
    assert env.bitrix == [] and env.telegram == []


def test_status_of_another_message_is_ignored(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    assert tasks.process_status(lead.id, status("failed", wamid="wamid.BOT-REPLY", code=131026)) == "not ours"
    lead.refresh_from_db()
    assert lead.delivery_status == "" and lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert env.bitrix == [] and env.telegram == []


def test_flow_failed_status_marks_the_lead_comments_and_notifies(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    assert tasks.process_status(lead.id, status("failed", code=131026)) == "failed"

    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_FAILED
    assert lead.delivery_status == "failed" and lead.delivery_error_code == "131026"
    assert comments(env) == ["AI: НЕ ДОСТАВЛЕНО · код 131026 · Message undeliverable"]
    expected = f"AI: НЕ ДОСТАВЛЕНО · Test Project · код 131026 · Message undeliverable\nСделка {lead.deal_id}: {deal_url(lead)}"
    assert notifications(env) == [{"USER_ID": 55, "MESSAGE": expected}]
    assert env.telegram == [(expected, FLOW_CHAT)]  # the flow's own chat, never the alert chat
    # Not counted by the autostop: no negative reply, no autostop.
    assert not WaqEvent.objects.filter(kind=WaqEvent.KIND_NEGATIVE_REPLY).exists()
    assert WaqSettings.load().autostop_active is False


def test_repeated_webhook_does_not_repeat_comments_or_notifications(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("failed", code=131026))
    assert tasks.process_status(lead.id, status("failed", code=131026)) == "unchanged"
    assert len(comments(env)) == 1 and len(notifications(env)) == 1 and len(env.telegram) == 1


def test_read_is_never_rolled_back_to_delivered(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("read"))
    assert tasks.process_status(lead.id, status("delivered")) == "unchanged"
    assert tasks.process_status(lead.id, status("sent")) == "unchanged"
    lead.refresh_from_db()
    assert lead.delivery_status == "read"
    assert lead.read_at is not None
    assert env.bitrix == []  # a timely delivery is not commented


def test_failure_after_delivery_is_not_trusted(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("delivered"))
    assert tasks.process_status(lead.id, status("failed", code=131026)) == "unchanged"
    lead.refresh_from_db()
    assert lead.delivery_status == "delivered" and lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert env.bitrix == [] and env.telegram == []


def test_failed_status_does_not_reopen_a_closed_lead(env):
    flow = flow_with_notify()
    lead = sent_lead(flow, state=WaqLead.STATE_QUALIFIED, replied_at=timezone.now())
    tasks.process_status(lead.id, status("failed", code=131026))
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.delivery_status == "failed"


def test_flow_without_notification_channels_only_comments(env):
    flow = flow_with_notify(notify_bitrix_user_id=None, notify_telegram=False)
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("failed", code=131026))
    assert len(comments(env)) == 1
    assert notifications(env) == [] and env.telegram == []


def test_flow_telegram_chat_overrides_the_alert_chat(env):
    flow = flow_with_notify(notify_bitrix_user_id=None, notify_telegram_chat_id=" -100999 ")
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("failed", code=131026))
    assert [chat for _text, chat in env.telegram] == ["-100999"]


def test_notification_failure_does_not_break_the_handling(env, monkeypatch):
    from separator.bitrix import crest

    def broken(app, method, data=None, **kw):
        if method == "im.notify.system.add":
            raise RuntimeError("bitrix is down")
        env.bitrix.append((method, data))
        return {"result": True}

    monkeypatch.setattr(crest, "call_method", broken)

    def telegram_down(text, chat_id=None, **kw):
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(alerts, "send_to_chat", telegram_down)
    flow = flow_with_notify()
    lead = sent_lead(flow)
    assert tasks.process_status(lead.id, status("failed", code=131026)) == "failed"
    assert len(comments(env)) == 1
    errors = WaqEvent.objects.filter(kind=WaqEvent.KIND_NOTIFY_ERROR)
    assert sorted(event.data["channel"] for event in errors) == ["bitrix", "telegram"]


def test_deal_link_is_left_out_without_a_portal(env):
    env.cfg.phone.line = None
    env.cfg.phone.save()
    flow = flow_with_notify()
    lead = sent_lead(flow)
    tasks.process_status(lead.id, status("failed", code=131026))
    assert notifications(env)[0]["MESSAGE"].endswith(f"\nСделка {lead.deal_id}")


# ------------------------------------------------------------ 2 h notice, 24 h silence


def test_undelivered_after_two_hours_is_noticed_once(env, hour):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    tasks.run_schedule()
    tasks.run_schedule()
    assert comments(env) == ["AI: пока не доставлено · 2 ч после отправки"]
    expected = f"AI: пока не доставлено · 2 ч после отправки · Test Project\nСделка {lead.deal_id}: {deal_url(lead)}"
    assert notifications(env) == [{"USER_ID": 55, "MESSAGE": expected}]
    assert env.telegram == [(expected, FLOW_CHAT)]
    lead.refresh_from_db()
    assert lead.undelivered_noticed_at is not None
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT  # the deal and the lead are not moved


def test_no_status_at_all_after_two_hours_is_noticed_too(env, hour):
    flow = flow_with_notify()
    sent_lead(flow, minutes_ago=121)
    tasks.run_schedule()
    assert comments(env) == ["AI: пока не доставлено · 2 ч после отправки"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"minutes_ago": 119},
        {"delivery_status": "delivered"},
        {"delivery_status": "read"},
        {"delivery_status": "failed", "state": WaqLead.STATE_FAILED},
        {"replied_at": timezone.now(), "state": WaqLead.STATE_QUALIFIED},
    ],
)
def test_no_undelivered_notice_when_not_due(env, hour, overrides):
    flow = flow_with_notify()
    sent_lead(flow, **{"minutes_ago": 121, **overrides})
    tasks.run_schedule()
    assert env.bitrix == [] and env.telegram == []


def test_no_undelivered_notice_for_a_lead_without_a_flow(env, hour):
    sent_lead(minutes_ago=121, delivery_status="sent")
    tasks.run_schedule()
    assert env.bitrix == [] and env.telegram == []


def test_late_delivery_after_the_notice_is_commented(env, hour):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    tasks.run_schedule()
    assert tasks.process_status(lead.id, status("delivered")) == "delivered"
    assert comments(env) == [
        "AI: пока не доставлено · 2 ч после отправки",
        "AI: доставлено с опозданием",
    ]
    assert len(notifications(env)) == 1  # the late delivery is a comment only
    # read after that: no second "late" comment
    tasks.process_status(lead.id, status("read"))
    assert len(comments(env)) == 2


def test_read_without_delivered_after_the_notice_is_a_late_delivery(env, hour):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    tasks.run_schedule()
    tasks.process_status(lead.id, status("read"))
    assert comments(env)[-1] == "AI: доставлено с опозданием"


@pytest.mark.parametrize(
    "delivery_status, comment",
    [
        ("read", "AI: прочитано, ответа нет"),
        ("delivered", "AI: доставлено, ответа нет"),
        ("sent", "AI: не доставлено, ответа нет"),
        ("", "AI: не доставлено, ответа нет"),
    ],
)
def test_flow_silence_comment_follows_the_delivery_status(env, hour, delivery_status, comment):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=25 * 60, delivery_status=delivery_status)
    assert tasks.run_schedule()["no_answer"] == 1
    tasks.run_schedule()
    assert comments(env) == [comment]  # once; no 2 h notice for a lead already given up on
    assert notifications(env) == [] and env.telegram == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER
    assert not any(method == "crm.deal.update" for method, _ in env.bitrix)
    assert env.graph.calls == []


def test_silence_of_a_lead_without_a_flow_leaves_no_comment(env, hour):
    sent_lead(minutes_ago=25 * 60, delivery_status="read")
    assert tasks.run_schedule()["no_answer"] == 1
    assert env.bitrix == []


# --------------------------------------------------------------- customer's question


@pytest.fixture()
def llm(monkeypatch):
    def fake(text, project):
        return fake.label

    fake.label = classify.QUAL_QUESTION
    monkeypatch.setattr(classify, "classify_text", fake)
    return fake


def question_message(body=QUESTION, message_id="wamid.Q1"):
    return {"id": message_id, "type": "text", "text": body}


def test_flow_question_notifies_with_the_question_verbatim(env, llm, caplog):
    flow = flow_with_notify()
    lead = sent_lead(flow, name="Test Person")
    with caplog.at_level(logging.DEBUG):
        assert tasks.process_reply(lead.id, question_message()) == "qualified"

    expected = (
        "AI: ВОПРОС КЛИЕНТА · Test Project\n"
        f"Test Person · {CUSTOMER}\n"
        f"{QUESTION}\n"
        f"Сделка {lead.deal_id}: {deal_url(lead)}"
    )
    assert notifications(env) == [{"USER_ID": 55, "MESSAGE": expected}]
    assert env.telegram == [(expected, FLOW_CHAT)]
    # The previous actions stay: flow reply, flow stage, the same comment.
    assert [call["payload"]["text"]["body"] for call in env.graph.calls] == ["FLOW-QUESTION"]
    assert ("crm.deal.update", {"id": lead.deal_id, "fields": {"STAGE_ID": "C5:FLOW_STAGE", "ASSIGNED_BY_ID": 88}}) in env.bitrix
    assert comments(env) == ["AI: КВАЛ · задал вопрос по объекту · Test Project · test_form"]
    # The question text is neither logged nor stored.
    assert QUESTION not in caplog.text
    assert QUESTION not in json.dumps([event.data for event in WaqEvent.objects.all()], ensure_ascii=False)


def test_question_is_cut_to_1000_characters(env, llm):
    flow = flow_with_notify(notify_telegram=False)
    lead = sent_lead(flow)
    tasks.process_reply(lead.id, question_message(body="Q" * 1500))
    message = notifications(env)[0]["MESSAGE"]
    assert "Q" * 1000 in message and "Q" * 1001 not in message


def test_one_notification_per_inbound_message(env, llm):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    tasks.process_reply(lead.id, question_message())
    assert tasks.process_reply(lead.id, question_message()) in ("duplicate", "not waiting")
    assert len(notifications(env)) == 1 and len(env.telegram) == 1


def test_question_notification_failure_does_not_break_the_reply(env, llm, monkeypatch, caplog):
    def telegram_down(text, chat_id=None, **kw):
        raise RuntimeError("telegram is down")

    monkeypatch.setattr(alerts, "send_to_chat", telegram_down)
    flow = flow_with_notify(notify_bitrix_user_id=None)
    lead = sent_lead(flow)
    with caplog.at_level(logging.DEBUG):
        assert tasks.process_reply(lead.id, question_message()) == "qualified"
    assert QUESTION not in caplog.text
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_NOTIFY_ERROR)
    assert QUESTION not in json.dumps(event.data)


def test_question_of_a_lead_without_a_flow_notifies_nobody(env, llm):
    lead = sent_lead()
    assert tasks.process_reply(lead.id, question_message()) == "qualified"
    assert notifications(env) == [] and env.telegram == []


def test_other_flow_replies_send_no_notification(env):
    flow = flow_with_notify()
    lead = sent_lead(flow)
    assert tasks.process_reply(lead.id, {"id": "wamid.B1", "type": "button", "text": "x", "payload": "waq:yes"}) == "qualified"
    assert notifications(env) == [] and env.telegram == []


# ------------------------------------------------------------------- notify + Telegram


def test_notify_does_nothing_for_a_lead_without_a_flow(env):
    lead = sent_lead()
    notify.notify(lead, notify.KIND_FAILED, "AI: test")
    assert env.bitrix == [] and env.telegram == []


def test_send_to_chat_uses_the_token_and_never_logs_the_text(cfg, settings, monkeypatch, caplog):
    settings.WAQ_TG_TOKEN = "test-token"
    posts = []

    def fake_post(url, json=None, timeout=None):
        posts.append(json)
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(alerts.requests, "post", fake_post)
    assert alerts.send_to_chat("secret question text", "-100999") is True
    assert posts == [{"chat_id": "-100999", "text": "[waq] secret question text", "disable_web_page_preview": True}]

    cfg.alert_chat_id = "-100111"
    cfg.save()
    # Review fix 3: no chat of the flow = not sent; never the alert chat.
    assert alerts.send_to_chat("secret question text", None) is False
    assert len(posts) == 1

    def failing_post(url, json=None, timeout=None):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(alerts.requests, "post", failing_post)
    with caplog.at_level(logging.DEBUG):
        assert alerts.send_to_chat("secret question text", "-100999") is False
    settings.WAQ_TG_TOKEN = ""
    with caplog.at_level(logging.DEBUG):
        assert alerts.send_to_chat("secret question text", "-100999") is False
    assert "secret question text" not in caplog.text


# ------------------------------------------------------------------ template project


def test_flow_lead_without_project_and_fallback_is_misconfigured(
    cfg, graph, alerts_sent, django_capture_on_commit_callbacks
):
    flow = make_flow(project_fallback="")
    lead = make_lead(campaign_id=flow.campaign_id, flow=flow, project="  ")
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == REASON_MISCONFIGURED
    assert graph.calls == []
    lead.refresh_from_db()
    assert lead.block_reason == REASON_MISCONFIGURED
    assert lead.confirmation_attempted_at is None
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_MISCONFIGURED).count() == 1
    assert len(alerts_sent) == 1 and f"deal {lead.deal_id}" in alerts_sent[0]


def test_lead_without_a_flow_and_without_project_is_still_sent(cfg, graph):
    cfg.project_fallback = ""
    cfg.save()
    lead = make_lead(project="")
    assert gate(lead.id, KIND_CONFIRMATION).sent


# ------------------------------------------------- review fix 3: no personal data


def crest_like_error(method, data):
    """What separator.bitrix.crest.call_method raises: the request data included."""
    return Exception(
        f"Failed to call bitrix: portal.example.test status 500, response: oops method: {method} data:{data}"
    )


PERSONAL = (QUESTION, CUSTOMER, CUSTOMER.lstrip("+"), "Test Person")


def assert_no_personal_data(caplog):
    stored = json.dumps([event.data for event in WaqEvent.objects.all()], ensure_ascii=False)
    for secret in PERSONAL:
        assert secret not in caplog.text
        assert secret not in stored


def test_notification_errors_never_carry_the_question_name_or_number(env, llm, monkeypatch, caplog):
    from separator.bitrix import crest

    def broken(app, method, data=None, **kw):
        if method == "im.notify.system.add":
            raise crest_like_error(method, data)
        env.bitrix.append((method, data))
        return {"result": {"CONTACT_ID": "501"}} if method == "crm.deal.get" else {"result": True}

    def telegram_down(text, chat_id=None, **kw):
        raise RuntimeError(f"telegram refused: {text}")

    monkeypatch.setattr(crest, "call_method", broken)
    monkeypatch.setattr(alerts, "send_to_chat", telegram_down)
    lead = sent_lead(flow_with_notify(), name="Test Person")
    with caplog.at_level(logging.DEBUG):
        assert tasks.process_reply(lead.id, question_message()) == "qualified"

    assert_no_personal_data(caplog)
    errors = {event.data["channel"]: event.data["error"] for event in WaqEvent.objects.filter(kind=WaqEvent.KIND_NOTIFY_ERROR)}
    assert errors == {"bitrix": "Exception (HTTP 500)", "telegram": "RuntimeError"}


def test_contact_reassign_error_never_carries_the_request(env, monkeypatch, caplog):
    from separator.bitrix import crest

    def broken(app, method, data=None, **kw):
        if method == "crm.contact.update":
            raise crest_like_error(method, {**data, "NAME": "Test Person", "PHONE": CUSTOMER})
        env.bitrix.append((method, data))
        return {"result": {"CONTACT_ID": "501"}} if method == "crm.deal.get" else {"result": True}

    monkeypatch.setattr(crest, "call_method", broken)
    lead = sent_lead(flow_with_notify(), name="Test Person")
    with caplog.at_level(logging.DEBUG):
        assert tasks.process_reply(lead.id, {"id": "wamid.B1", "type": "button", "text": "x", "payload": "waq:yes"}) == "qualified"

    assert_no_personal_data(caplog)
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_BITRIX_ERROR)
    assert event.data["error"] == "crm.contact.update: Exception (HTTP 500)"
    # The deal is still moved.
    assert [method for method, _data in env.bitrix].count("crm.deal.update") == 1


@pytest.mark.parametrize(
    "kind", [notify.KIND_QUESTION, notify.KIND_FAILED, notify.KIND_UNDELIVERED, notify.KIND_UNCLEAR]
)
def test_flow_telegram_without_its_own_chat_never_goes_to_the_alert_chat(env, kind):
    flow = flow_with_notify(notify_bitrix_user_id=None, notify_telegram_chat_id="  ")
    lead = sent_lead(flow)
    notify.notify(lead, kind, "AI: test")
    assert env.telegram == []
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_NOTIFY_ERROR)
    assert event.data == {"deal_id": lead.deal_id, "kind": kind, "channel": "telegram", "error": "no chat"}


def test_send_to_chat_never_falls_back_to_the_alert_chat(cfg, settings, monkeypatch):
    settings.WAQ_TG_TOKEN = "test-token"
    cfg.alert_chat_id = "-100111"
    cfg.save()
    posts = []
    monkeypatch.setattr(alerts.requests, "post", lambda url, json=None, timeout=None: posts.append(json))
    assert alerts.send_to_chat("secret question text", None) is False
    assert alerts.send_to_chat("secret question text", "  ") is False
    assert posts == []


# ------------------------------------------- review fix 7: replied, then silence


def replied_lead(flow=None, hours_ago=25, **overrides):
    at = timezone.now() - timedelta(hours=hours_ago)
    values = {"replied_at": at, "last_inbound_at": at, "delivery_status": "read"}
    values.update(overrides)
    return sent_lead(flow, minutes_ago=hours_ago * 60 + 5, **values)


def test_flow_lead_that_replied_is_closed_a_day_after_its_last_message(env, hour):
    flow = flow_with_notify()
    lead = replied_lead(flow)
    result = tasks.run_schedule()
    assert result["closed_after_reply"] == 1
    tasks.run_schedule()
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER and lead.no_answer_at is not None
    assert comments(env) == ["AI: ответа по существу нет · диалог закрыт"]  # once, not the silence one
    assert not any(method == "crm.deal.update" for method, _ in env.bitrix)
    assert notifications(env) == [] and env.telegram == [] and env.graph.calls == []


def test_flow_lead_with_a_recent_message_stays_open(env, hour):
    flow = flow_with_notify()
    # First answer 30 h ago, the latest one 2 h ago.
    lead = replied_lead(flow, hours_ago=30, last_inbound_at=timezone.now() - timedelta(hours=2))
    assert tasks.run_schedule()["closed_after_reply"] == 0
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert env.bitrix == []


def test_flow_lead_replied_before_the_new_field_falls_back_to_replied_at(env, hour):
    flow = flow_with_notify()
    lead = replied_lead(flow, last_inbound_at=None)
    assert tasks.run_schedule()["closed_after_reply"] == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER


def test_lead_without_a_flow_that_replied_is_left_waiting(env, hour):
    lead = replied_lead()
    assert tasks.run_schedule()["closed_after_reply"] == 0
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert env.bitrix == []


def test_message_after_the_close_is_not_handled_but_one_sent_before_is(env, hour):
    flow = flow_with_notify()
    lead = replied_lead(flow)
    tasks.run_schedule()
    lead.refresh_from_db()
    after = {"id": "wamid.LATE1", "type": "button", "text": "Yes", "payload": "waq:yes",
             "timestamp": str(int((lead.no_answer_at + timedelta(minutes=1)).timestamp()))}
    assert tasks.process_reply(lead.id, after) == "not waiting"
    before = dict(after, id="wamid.LATE2", timestamp=str(int((lead.no_answer_at - timedelta(minutes=1)).timestamp())))
    # The existing "answered before no_answer" rule: a message Meta stamped
    # before the close is still handled (here: the Yes button qualifies).
    assert tasks.process_reply(lead.id, before) == "qualified"


# ------------------------------- review fix 8: a status before the wamid is saved


def test_unknown_status_is_parked_with_the_senior_status_only(cfg, queued_statuses):
    from django.core.cache import cache

    for name in ("sent", "delivered", "sent", "failed"):
        assert hooks.handle_status_value(status_value(raw_status("wamid.EARLY", name)), cfg.phone) == ["not ours"]
    parked = cache.get("waq:st:wamid.EARLY")
    assert parked["status"] == "delivered" and parked["id"] == "wamid.EARLY"
    assert CUSTOMER.lstrip("+") not in json.dumps(parked)
    hooks.handle_status_value(status_value(raw_status("wamid.EARLY", "read")), cfg.phone)
    assert cache.get("waq:st:wamid.EARLY")["status"] == "read"
    hooks.handle_status_value(status_value(raw_status("wamid.EARLY2", "sent")), cfg.phone)
    hooks.handle_status_value(status_value(raw_status("wamid.EARLY2", "failed", code=131026)), cfg.phone)
    assert cache.get("waq:st:wamid.EARLY2")["status"] == "failed"
    assert queued_statuses == []


def test_known_status_is_queued_not_parked(cfg, queued_statuses):
    from django.core.cache import cache

    sent_lead()
    hooks.handle_status_value(status_value(raw_status(CONF_WAMID, "sent")), cfg.phone)
    assert len(queued_statuses) == 1
    assert cache.get(f"waq:st:{CONF_WAMID}") is None


def test_cache_failure_never_breaks_the_status_hook(cfg, queued_statuses, monkeypatch):
    from django.core.cache import cache

    def boom(*args, **kwargs):
        raise ConnectionError("redis is gone")

    monkeypatch.setattr(cache, "get", boom)
    monkeypatch.setattr(cache, "set", boom)
    sent_lead()
    value = status_value(raw_status("wamid.EARLY", "delivered"), raw_status(CONF_WAMID, "read"))
    assert hooks.handle_status_value(value, cfg.phone) == ["not ours", "queued"]


def test_gate_replays_a_status_parked_before_the_wamid_was_saved(
    cfg, graph, queued_statuses, django_capture_on_commit_callbacks
):
    # The fake Graph answers the first send with wamid.TEST1; Meta's status of
    # it arrived before the gate saved that wamid.
    hooks.handle_status_value(status_value(raw_status("wamid.TEST1", "delivered")), cfg.phone)
    assert queued_statuses == []
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == "sent"
        # Not before the wamid is committed.
        assert queued_statuses == []
    assert len(queued_statuses) == 1
    args = queued_statuses[0]["args"]
    assert args[0] == lead.id and args[1]["id"] == "wamid.TEST1" and args[1]["status"] == "delivered"
    # The replayed status is handled like any other.
    assert tasks.process_status(*args) == "delivered"
    lead.refresh_from_db()
    assert lead.delivery_status == "delivered"


def test_gate_without_a_parked_status_queues_nothing(cfg, graph, queued_statuses, django_capture_on_commit_callbacks):
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True) as callbacks:
        assert gate(lead.id, KIND_CONFIRMATION).status == "sent"
    # the parked-status replay and the journal row of the template
    assert len(callbacks) == 2
    assert queued_statuses == []


# --------------------------- review fix 11: the 2 h notice re-checks the lead


@pytest.mark.parametrize(
    "change",
    [
        {"replied_at": timezone.now()},
        {"state": WaqLead.STATE_QUALIFIED},
        {"delivery_status": "delivered"},
        {"undelivered_noticed_at": timezone.now()},
    ],
)
def test_undelivered_claim_rechecks_the_lead(env, change):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    # What a reply / status committed between the scheduler's SELECT and its claim.
    WaqLead.objects.filter(pk=lead.pk).update(**change)
    assert tasks._claim_undelivered_notice(lead.pk, timezone.now()) is False
    assert env.bitrix == []


def test_undelivered_claim_takes_a_still_silent_lead(env):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    assert tasks._claim_undelivered_notice(lead.pk, timezone.now()) is True
    assert tasks._claim_undelivered_notice(lead.pk, timezone.now()) is False


# ------------------------------- review fix 13: one late-delivery comment


def test_sent_after_the_notice_is_not_a_late_delivery(env, hour):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121)  # no status at all
    tasks.run_schedule()
    assert tasks.process_status(lead.id, status("sent")) == "sent"
    assert comments(env) == ["AI: пока не доставлено · 2 ч после отправки"]
    assert tasks.process_status(lead.id, status("delivered")) == "delivered"
    tasks.process_status(lead.id, status("read"))
    assert comments(env) == ["AI: пока не доставлено · 2 ч после отправки", "AI: доставлено с опозданием"]


def test_delivered_after_read_keeps_its_time_and_no_second_comment(env, hour):
    flow = flow_with_notify()
    lead = sent_lead(flow, minutes_ago=121, delivery_status="sent")
    tasks.run_schedule()
    tasks.process_status(lead.id, status("read"))
    lead.refresh_from_db()
    assert lead.delivered_at is None and lead.read_at is not None
    delivered = dict(status("delivered"), timestamp="1791799990")
    tasks.process_status(lead.id, delivered)
    lead.refresh_from_db()
    assert lead.delivery_status == "read"
    assert lead.delivered_at is not None and int(lead.delivered_at.timestamp()) == 1791799990
    assert comments(env).count("AI: доставлено с опозданием") == 1
    # A repeat changes nothing.
    assert tasks.process_status(lead.id, delivered) == "unchanged"


# ------------------------------------------------------ Bitrix kinds (v4, 11.12)


@pytest.mark.parametrize("kinds", ["", "  "])
def test_empty_bitrix_kinds_send_every_kind_to_bitrix(env, kinds):
    flow = flow_with_notify(notify_bitrix_kinds=kinds)
    lead = sent_lead(flow)
    for kind in notify.KINDS:
        notify.notify(lead, kind, f"TEXT {kind}")
    assert [n["MESSAGE"].split("\n")[0] for n in notifications(env)] == [f"TEXT {k}" for k in notify.KINDS]
    assert len(env.telegram) == len(notify.KINDS)


def test_bitrix_kinds_filter_bitrix_only_telegram_gets_everything(env):
    flow = flow_with_notify(notify_bitrix_kinds=" Booked ")
    lead = sent_lead(flow)
    for kind in notify.KINDS:
        notify.notify(lead, kind, f"TEXT {kind}")
    assert [n["MESSAGE"].split("\n")[0] for n in notifications(env)] == ["TEXT booked"]
    assert all(n["USER_ID"] == 55 for n in notifications(env))
    assert [text.split("\n")[0] for text, _chat in env.telegram] == [f"TEXT {k}" for k in notify.KINDS]
    assert not WaqEvent.objects.filter(kind=WaqEvent.KIND_NOTIFY_ERROR).exists()


def test_bitrix_kinds_several_and_no_bitrix_user(env):
    flow = flow_with_notify(notify_bitrix_kinds="booked,deal_not_updated, human")
    lead = sent_lead(flow)
    for kind in notify.KINDS:
        notify.notify(lead, kind, f"TEXT {kind}")
    assert [n["MESSAGE"].split("\n")[0] for n in notifications(env)] == [
        "TEXT deal_not_updated", "TEXT booked", "TEXT human",
    ]
    nobody = flow_with_notify(campaign_id="90000000077", notify_bitrix_user_id=None, notify_bitrix_kinds="booked")
    other = sent_lead(nobody, phone="+447700900222")
    notify.notify(other, notify.KIND_BOOKED, "TEXT")
    assert len(notifications(env)) == 3


def test_flow_clean_refuses_unknown_bitrix_kinds():
    from django.core.exceptions import ValidationError

    flow = flow_with_notify(notify_bitrix_kinds="booked, bookd")
    with pytest.raises(ValidationError) as error:
        flow.full_clean()
    assert "notify_bitrix_kinds" in error.value.message_dict
    assert "bookd" in error.value.message_dict["notify_bitrix_kinds"][0]
    for value in ("", "booked", " BOOKED , deal_not_updated ", ",".join(notify.KINDS)):
        flow.notify_bitrix_kinds = value
        flow.full_clean()  # no error


def test_bitrix_kinds_field_is_in_the_flow_admin():
    from django.contrib import admin as django_admin

    from separator.waq.models import WaqFlow

    model_admin = django_admin.site._registry[WaqFlow]
    fields = [f for _name, options in model_admin.fieldsets for f in options["fields"]]
    assert "notify_bitrix_kinds" in fields
