"""process_reply(): buttons, media, LLM (mocked), dedup, autostop, side effects."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from separator.bitrix.models import Bitrix, Connector, Line
from separator.waq import classify, tasks
from separator.waq.models import WaqEvent, WaqLead, WaqPhone, WaqSettings

from .conftest import CUSTOMER, make_lead

pytestmark = pytest.mark.django_db


@pytest.fixture()
def bot(cfg, graph, alerts_sent, monkeypatch, settings):
    """Configured texts, a Bitrix line, recorded Bitrix calls."""
    portal = Bitrix.objects.create(domain="portal.example.test", member_id="test-member")
    connector = Connector.objects.create(service="waba", code="test-connector")
    line = Line.objects.create(line_id="7", connector=connector, portal=portal)
    cfg.phone.line = line
    cfg.phone.save()
    cfg.reply_qual = "QUAL-TEXT"
    cfg.reply_qual_question = "QUESTION-TEXT"
    cfg.reply_bot = "BOT-TEXT"
    cfg.reply_not_me = "NOTME-TEXT"
    cfg.reply_stop = "STOP-TEXT"
    cfg.reply_who = "WHO-TEXT {{1}}"
    cfg.reply_company = "COMPANY-TEXT"
    cfg.qualified_stage_id = "C0:TEST_STAGE"
    cfg.responsible_user_id = 77
    cfg.save()
    settings.ANTHROPIC_API_KEY = ""

    bitrix_calls = []
    open_line = []
    monkeypatch.setattr(tasks, "_app_instance", lambda cfg: SimpleNamespace(id="app-instance-1"))
    from separator.bitrix import crest
    from separator.bitrix import tasks as bitrix_tasks

    # crm.deal.get answers with `deal`; a method listed in `failing` raises.
    deal = {"CONTACT_ID": "501"}
    failing = set()
    # method -> the answer it gives instead of {"result": True}.
    answers = {}

    def fake_call_method(app, method, data=None, **kw):
        bitrix_calls.append((method, data))
        if method in failing:
            raise Exception(f"{method}: test failure")
        if method in answers:
            return answers[method]
        if method == "crm.deal.get":
            return {"result": dict(deal)}
        return {"result": True}

    monkeypatch.setattr(crest, "call_method", fake_call_method)
    monkeypatch.setattr(bitrix_tasks.send_messages, "apply_async", lambda *a, **kw: open_line.append(kw))
    return SimpleNamespace(
        cfg=cfg,
        graph=graph,
        alerts=alerts_sent,
        bitrix=bitrix_calls,
        open_line=open_line,
        deal=deal,
        failing=failing,
        answers=answers,
    )


def comment_payload(lead, text):
    return {"fields": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal", "COMMENT": text}}


def waiting_lead(**overrides):
    values = {
        "state": WaqLead.STATE_CONFIRMATION_SENT,
        "confirmation_attempted_at": timezone.now() - timedelta(hours=1),
        "confirmation_sent_at": timezone.now() - timedelta(hours=1),
    }
    values.update(overrides)
    return make_lead(**values)


def button(payload, message_id="wamid.B1", text="Test Button Label"):
    """An inbound quick-reply tap as slimmed by the hook (fictional label)."""
    return {"id": message_id, "type": "button", "text": text, "payload": payload}


def text_message(body, message_id="wamid.T1"):
    return {"id": message_id, "type": "text", "text": body}


def sent_texts(graph):
    return [call["payload"]["text"]["body"] for call in graph.calls if call["payload"]["type"] == "text"]


@pytest.fixture()
def llm(monkeypatch):
    """Fake classifier: returns `llm.label`, records what it was given."""
    seen = []

    def fake(text, project):
        seen.append((text, project))
        return fake.label

    fake.label = classify.QUAL
    fake.seen = seen
    monkeypatch.setattr(classify, "classify_text", fake)
    return fake


def test_yes_button_qualifies(bot):
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"

    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.outcome_source == "button"
    assert lead.replied_at is not None
    assert sent_texts(bot.graph) == ["QUAL-TEXT"]
    assert bot.graph.calls[0]["endpoint"] == "test-phone-id-1/messages"
    # Operator sees the bot reply as a system message, ~20 s later.
    assert bot.open_line[0]["countdown"] == 20
    assert bot.open_line[0]["kwargs"] == {"manager_id": 0}
    assert bot.open_line[0]["args"][1:] == [CUSTOMER, "QUAL-TEXT", "test-connector", "7"]
    methods = [method for method, _ in bot.bitrix]
    assert methods == ["crm.deal.update", "crm.timeline.comment.add"]
    assert bot.bitrix[0][1] == {"id": lead.deal_id, "fields": {"STAGE_ID": "C0:TEST_STAGE", "ASSIGNED_BY_ID": 77}}
    comment = bot.bitrix[1][1]["fields"]
    assert comment["ENTITY_TYPE"] == "deal" and comment["ENTITY_ID"] == lead.deal_id
    assert comment["COMMENT"] == "AI: КВАЛ · подтвердил заявку · Test Project · test_form"


def test_no_button_opts_out_and_records_the_negative_reply(bot):
    lead = waiting_lead(preferred_channel="telegram", lead_created_at=timezone.now() - timedelta(seconds=600))
    assert tasks.process_reply(lead.id, button("waq:no")) == "not_lead"

    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NOT_LEAD
    assert sent_texts(bot.graph) == ["NOTME-TEXT"]
    phone = WaqPhone.objects.get(phone=CUSTOMER)
    assert phone.opted_out and phone.opt_out_reason == "not_me"
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_NEGATIVE_REPLY)
    assert event.data["deal_id"] == lead.deal_id
    assert event.data["form_type"] == "test_form"
    assert event.data["preferred_channel"] == "telegram"
    assert 590 <= event.data["seconds_from_lead"] <= 700
    # Stage untouched; a timeline comment; the bot reply mirrored to the operator.
    assert bot.bitrix == [("crm.timeline.comment.add", comment_payload(lead, "AI: НЕ ЛИД · нажал кнопку «нет»"))]
    assert bot.open_line[0]["args"][1:3] == [CUSTOMER, "NOTME-TEXT"]
    assert bot.open_line[0]["countdown"] == 20 and bot.open_line[0]["kwargs"] == {"manager_id": 0}


def test_same_message_id_twice_is_processed_once(bot, llm):
    llm.label = classify.WHO  # WHO keeps the lead waiting, so only the dedup protects
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("who is this?")) == "who"
    assert tasks.process_reply(lead.id, text_message("who is this?")) == "duplicate"
    assert sent_texts(bot.graph) == ["WHO-TEXT Test Project"]
    assert len(llm.seen) == 1


def test_who_uses_the_fallback_project(bot, llm):
    llm.label = classify.WHO
    lead = waiting_lead(project="")
    tasks.process_reply(lead.id, text_message("who?"))
    assert sent_texts(bot.graph) == ["WHO-TEXT Test Project Fallback"]
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


def test_company_keeps_waiting(bot, llm):
    llm.label = classify.COMPANY
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("which agency is this?"))
    assert sent_texts(bot.graph) == ["COMPANY-TEXT"]
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


@pytest.mark.parametrize("mtype", ["audio", "image", "video", "document"])
def test_media_qualifies_without_the_llm(bot, llm, mtype):
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, {"id": f"wamid.M-{mtype}", "type": mtype}) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.outcome_source == "media"
    assert llm.seen == []
    assert "медиа, не расшифровано" in bot.bitrix[-1][1]["fields"]["COMMENT"]


def test_text_question_qualifies_with_its_own_reply(bot, llm):
    llm.label = classify.QUAL_QUESTION
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("what is the payment plan?"))
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.outcome_source == "llm"
    assert sent_texts(bot.graph) == ["QUESTION-TEXT"]
    # Only the text and the project reach the model.
    assert llm.seen == [("what is the payment plan?", "Test Project")]


def test_stop_text_opts_out(bot, llm):
    llm.label = classify.STOP
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("stop writing to me")) == "stopped"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_STOPPED
    assert WaqPhone.objects.get(phone=CUSTOMER).opt_out_reason == "stop"
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_STOP).count() == 1
    assert sent_texts(bot.graph) == ["STOP-TEXT"]


def test_llm_unavailable_keeps_waiting_and_alerts(bot):
    # No ANTHROPIC_API_KEY (set to "" by the fixture): the real classifier refuses.
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("hello")) == "unclassified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert bot.graph.calls == []  # no reply to the customer
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_LLM_ERROR).count() == 1
    assert bot.bitrix == [
        (
            "crm.timeline.comment.add",
            {"fields": {"ENTITY_ID": lead.deal_id, "ENTITY_TYPE": "deal", "COMMENT": "AI: не классифицировано"}},
        )
    ]
    assert len(bot.alerts) == 1


def test_llm_unsure_is_treated_as_unavailable(bot, llm):
    llm.label = classify.UNSURE
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclassified"
    assert bot.graph.calls == []


def test_empty_reply_text_still_runs_the_actions(bot):
    bot.cfg.reply_qual = ""
    bot.cfg.save()
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:yes"))
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert bot.graph.calls == []
    assert bot.open_line == []
    assert [method for method, _ in bot.bitrix] == ["crm.deal.update", "crm.timeline.comment.add"]


def test_manual_stop_blocks_the_reply_but_not_bitrix(bot):
    bot.cfg.enabled = False
    bot.cfg.save()
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bot.graph.calls == []  # no outbound WhatsApp at all
    assert bot.open_line == []  # nothing was sent, nothing to mirror
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert [method for method, _ in bot.bitrix] == ["crm.deal.update", "crm.timeline.comment.add"]
    assert bot.bitrix[0][1]["fields"] == {"STAGE_ID": "C0:TEST_STAGE", "ASSIGNED_BY_ID": 77}
    assert bot.bitrix[1][1]["fields"]["COMMENT"] == (
        "AI: КВАЛ · подтвердил заявку · Test Project · test_form · ответ клиенту не отправлен: ручной стоп"
    )


def test_manual_stop_note_on_a_negative_reply(bot):
    bot.cfg.enabled = False
    bot.cfg.save()
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:no"))
    assert bot.graph.calls == []
    assert bot.bitrix == [
        (
            "crm.timeline.comment.add",
            comment_payload(lead, "AI: НЕ ЛИД · нажал кнопку «нет» · ответ клиенту не отправлен: ручной стоп"),
        )
    ]


def test_autostop_blocks_only_templates_not_replies(bot):
    bot.cfg.autostop_active = True
    bot.cfg.autostop_reason = "test"
    bot.cfg.save()
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert sent_texts(bot.graph) == ["QUAL-TEXT"]
    assert len(bot.open_line) == 1
    assert [method for method, _ in bot.bitrix] == ["crm.deal.update", "crm.timeline.comment.add"]
    assert "не отправлен" not in bot.bitrix[1][1]["fields"]["COMMENT"]


@pytest.mark.parametrize(
    "label, reply, comment",
    [
        (classify.STOP, "STOP-TEXT", "AI: СТОП"),
        (classify.WHO, "WHO-TEXT Test Project", "AI: спросил „кто это“"),
        (classify.COMPANY, "COMPANY-TEXT", "AI: спросил „какая компания“"),
        (classify.NOT_LEAD, "NOTME-TEXT", "AI: НЕ ЛИД · по тексту ответа: не оставлял заявку / ошибся номером / спам / не по делу"),
        (classify.BOT, "BOT-TEXT", "AI: КВАЛ · спросил, не бот ли · Test Project · test_form"),
        (classify.QUAL_QUESTION, "QUESTION-TEXT", "AI: КВАЛ · задал вопрос по объекту · Test Project · test_form"),
    ],
)
def test_every_bot_reply_is_mirrored_and_commented(bot, llm, label, reply, comment):
    llm.label = label
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("some text"))
    assert sent_texts(bot.graph) == [reply]
    assert len(bot.open_line) == 1
    assert bot.open_line[0]["args"][1:3] == [CUSTOMER, reply]
    assert bot.open_line[0]["countdown"] == 20
    comments = [data["fields"]["COMMENT"] for method, data in bot.bitrix if method == "crm.timeline.comment.add"]
    assert comments == [comment]
    updates = [method for method, _ in bot.bitrix if method == "crm.deal.update"]
    # The stage changes only for a qualified lead, never for NOT_LEAD / STOP / WHO / COMPANY.
    assert len(updates) == (1 if label in (classify.BOT, classify.QUAL_QUESTION) else 0)


def test_failed_reply_is_noted_and_not_mirrored(bot):
    bot.graph.error = "outside the 24h window"
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bot.open_line == []
    assert bot.bitrix[-1][1]["fields"]["COMMENT"].endswith("ответ клиенту не отправлен: ошибка отправки")


def test_bitrix_failure_does_not_cancel_the_rest(bot, monkeypatch):
    from separator.bitrix import crest

    def broken(app, method, data=None, **kw):
        raise Exception("bitrix is down")

    monkeypatch.setattr(crest, "call_method", broken)
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert sent_texts(bot.graph) == ["QUAL-TEXT"]
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_BITRIX_ERROR).count() == 2


def test_already_qualified_lead_is_left_alone(bot):
    lead = waiting_lead(state=WaqLead.STATE_QUALIFIED)
    assert tasks.process_reply(lead.id, button("waq:no")) == "not waiting"
    assert bot.graph.calls == []


def test_stickers_and_reactions_are_ignored(bot, llm):
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, {"id": "wamid.S1", "type": "sticker"}) == "ignored"
    assert tasks.process_reply(lead.id, {"id": "wamid.R1", "type": "reaction"}) == "ignored"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert bot.graph.calls == [] and llm.seen == []


# ------------------------------------------------------------------- autostop


def _negatives(count):
    for _ in range(count):
        WaqEvent.objects.create(kind=WaqEvent.KIND_NEGATIVE_REPLY, data={})


def test_third_negative_reply_in_24h_triggers_autostop(bot, django_capture_on_commit_callbacks):
    _negatives(2)
    lead = waiting_lead()
    with django_capture_on_commit_callbacks(execute=True):
        tasks.process_reply(lead.id, button("waq:no"))
    settings_row = WaqSettings.load()
    assert settings_row.autostop_active is True
    assert "3 negative replies" in settings_row.autostop_reason
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_AUTOSTOP).count() == 1
    assert any("AUTOSTOP" in text for text in bot.alerts)


def test_old_negative_replies_do_not_count(bot):
    _negatives(2)
    WaqEvent.objects.update(created_at=timezone.now() - timedelta(hours=25))
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:no"))
    assert WaqSettings.load().autostop_active is False


def test_negative_share_above_30_percent_triggers_autostop(bot):
    # 5 confirmations in 24h (the lead itself is one of them), 2 negatives = 40%.
    for i in range(4):
        make_lead(
            phone=f"+1555010{2000 + i}",
            state=WaqLead.STATE_REMINDER_SENT,
            confirmation_sent_at=timezone.now(),
            confirmation_attempted_at=timezone.now(),
        )
    _negatives(1)
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:no"))
    settings_row = WaqSettings.load()
    assert settings_row.autostop_active is True
    assert "2 negative replies to 5 confirmations" in settings_row.autostop_reason


def test_negative_share_at_20_percent_does_not_trigger(bot):
    for i in range(9):
        make_lead(
            phone=f"+1555010{3000 + i}",
            state=WaqLead.STATE_REMINDER_SENT,
            confirmation_sent_at=timezone.now(),
            confirmation_attempted_at=timezone.now(),
        )
    _negatives(1)
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:no"))
    assert WaqSettings.load().autostop_active is False


# --------------------------------------------------------- the Claude request


class _FakeMessages:
    def __init__(self, owner):
        self.owner = owner

    def create(self, **kwargs):
        self.owner.requests.append(kwargs)
        if self.owner.error:
            raise self.owner.error
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=json.dumps({"class": self.owner.answer})),
            ],
        )


class _FakeAnthropic:
    requests = []
    clients = []
    answer = "QUAL"
    error = None

    def __init__(self, **kwargs):
        _FakeAnthropic.clients.append(kwargs)
        self.messages = _FakeMessages(_FakeAnthropic)


@pytest.fixture()
def fake_sdk(monkeypatch, settings):
    import anthropic

    settings.ANTHROPIC_API_KEY = "test-key-not-real"
    _FakeAnthropic.requests = []
    _FakeAnthropic.clients = []
    _FakeAnthropic.answer = "QUAL"
    _FakeAnthropic.error = None
    monkeypatch.setattr(anthropic, "Anthropic", _FakeAnthropic)
    return _FakeAnthropic


def test_claude_request_shape(fake_sdk):
    fake_sdk.answer = "BOT"
    assert classify.classify_text("are you a bot?", "Test Project") == "BOT"
    client = fake_sdk.clients[0]
    assert client["timeout"] == 30.0 and client["max_retries"] <= 1
    request = fake_sdk.requests[0]
    assert request["model"] == "claude-opus-5-6"
    assert request["output_config"]["effort"] == "low"
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["output_config"]["format"]["schema"]["properties"]["class"]["enum"] == classify.CLASSES
    assert "thinking" not in request  # never disabled on this model
    content = request["messages"][0]["content"]
    assert "are you a bot?" in content and "Test Project" in content


def test_claude_request_never_contains_phone_or_name(bot, fake_sdk):
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("yes that was my enquiry"))
    sent = json.dumps(fake_sdk.requests, ensure_ascii=False)
    assert CUSTOMER not in sent and CUSTOMER.lstrip("+") not in sent
    assert "Test Person" not in sent
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED


def test_claude_error_becomes_unavailable(fake_sdk):
    fake_sdk.error = RuntimeError("overloaded")
    with pytest.raises(classify.ClassifierUnavailable):
        classify.classify_text("hello", "Test Project")


def test_claude_garbage_answer_becomes_unavailable(fake_sdk):
    fake_sdk.answer = "MAYBE"
    with pytest.raises(classify.ClassifierUnavailable):
        classify.classify_text("hello", "Test Project")


# ------------------------------------------- structured output: stop reasons, blocks


def _answer(*texts, stop_reason="end_turn"):
    content = [SimpleNamespace(type="thinking", thinking="")]
    content += [SimpleNamespace(type="text", text=text) for text in texts]
    return SimpleNamespace(stop_reason=stop_reason, content=content)


def _scripted(monkeypatch, fake_sdk, responses):
    """The fake SDK answers with these responses, one per request."""
    queue = list(responses)

    def create(self, **kwargs):
        self.owner.requests.append(kwargs)
        return queue.pop(0)

    monkeypatch.setattr(_FakeMessages, "create", create)


def test_the_last_text_block_is_the_answer(fake_sdk, monkeypatch):
    _scripted(monkeypatch, fake_sdk, [_answer('{"class": "ST', '{"class": "QUAL"}')])
    assert classify.classify_text("yes", "Test Project") == "QUAL"


def test_a_schema_failure_is_discarded_and_sent_again(fake_sdk, monkeypatch):
    failed = _answer('{"class": "STOP"}', stop_reason="schema_enforcement_failed")
    _scripted(monkeypatch, fake_sdk, [failed, _answer('{"class": "QUAL"}')])
    assert classify.classify_text("yes", "Test Project") == "QUAL"
    assert len(fake_sdk.requests) == 2 and fake_sdk.requests[0] == fake_sdk.requests[1]


def test_schema_failures_are_retried_a_limited_number_of_times(fake_sdk, monkeypatch):
    failed = _answer('{"class": "STOP"}', stop_reason="schema_enforcement_failed")
    _scripted(monkeypatch, fake_sdk, [failed] * 10)
    with pytest.raises(classify.ClassifierUnavailable) as caught:
        classify.classify_text("yes", "Test Project")
    assert caught.value.kind == "schema_enforcement_failed"
    assert len(fake_sdk.requests) == classify.SCHEMA_RETRIES + 1


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
def test_an_incomplete_answer_is_never_used(fake_sdk, monkeypatch, stop_reason):
    _scripted(monkeypatch, fake_sdk, [_answer('{"class": "QUAL"}', stop_reason=stop_reason)])
    with pytest.raises(classify.ClassifierUnavailable) as caught:
        classify.classify_text("yes", "Test Project")
    assert caught.value.kind == stop_reason
    assert len(fake_sdk.requests) == 1


@pytest.mark.parametrize("texts, kind", [((), "no_answer"), (("not json",), "bad_answer"), (("[1]",), "bad_answer")])
def test_an_unusable_answer_is_unavailable(fake_sdk, monkeypatch, texts, kind):
    _scripted(monkeypatch, fake_sdk, [_answer(*texts)])
    with pytest.raises(classify.ClassifierUnavailable) as caught:
        classify.classify_text("yes", "Test Project")
    assert caught.value.kind == kind


# ------------------------------------------- Anthropic API errors (all -> unavailable)


def _api_error(status, message):
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    response = httpx2.Response(status, request=request, json=body)
    error_class = {
        400: anthropic.BadRequestError,
        401: anthropic.AuthenticationError,
        429: anthropic.RateLimitError,
        500: anthropic.InternalServerError,
    }[status]
    return error_class(f"Error code: {status} - {body}", response=response, body=body)


CREDIT_MESSAGE = "Your credit balance is too low to access the Anthropic API."


def test_credit_balance_error_goes_to_the_unavailable_branch(bot, fake_sdk):
    fake_sdk.error = _api_error(400, CREDIT_MESSAGE)
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("yes that was my enquiry")) == "unclassified"

    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT  # keeps waiting
    assert bot.graph.calls == []  # nothing is sent to the customer
    assert [method for method, _ in bot.bitrix] == ["crm.timeline.comment.add"]
    assert bot.bitrix[0][1]["fields"]["COMMENT"] == "AI: не классифицировано"
    assert len(bot.alerts) == 1 and "credit_balance_too_low" in bot.alerts[0]
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_LLM_ERROR)
    assert event.data["error_kind"] == "credit_balance_too_low"


@pytest.mark.parametrize(
    "make_error, kind",
    [
        (lambda: _api_error(401, "invalid x-api-key"), "auth_401"),
        (lambda: _api_error(429, "rate limited"), "rate_limit_429"),
        (lambda: _api_error(500, "overloaded"), "server_500"),
        (lambda: __import__("anthropic").APITimeoutError(request=__import__("httpx2").Request("POST", "https://api.anthropic.com/v1/messages")), "timeout"),
        (lambda: RuntimeError("unexpected"), "RuntimeError"),
    ],
)
def test_every_api_error_is_unavailable_with_its_kind(bot, fake_sdk, make_error, kind):
    fake_sdk.error = make_error()
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, text_message("hello")) == "unclassified"
    assert bot.graph.calls == []
    assert f"[{kind}]" in bot.alerts[0]


def test_buttons_work_without_the_llm(bot, fake_sdk):
    fake_sdk.error = _api_error(400, CREDIT_MESSAGE)
    yes_lead = waiting_lead()
    no_lead = waiting_lead(phone="+15550100003")
    assert tasks.process_reply(yes_lead.id, button("waq:yes")) == "qualified"
    assert tasks.process_reply(no_lead.id, button("waq:no", message_id="wamid.B2")) == "not_lead"
    assert fake_sdk.requests == []  # Claude was never called
    assert bot.alerts == []


def test_model_and_effort_come_from_settings(fake_sdk, settings):
    settings.WAQ_ANTHROPIC_MODEL = "claude-sonnet-5-5"
    settings.WAQ_ANTHROPIC_EFFORT = "medium"
    classify.classify_text("hello", "Test Project")
    request = fake_sdk.requests[0]
    assert request["model"] == "claude-sonnet-5-5"
    assert request["output_config"]["effort"] == "medium"


def test_model_and_effort_defaults(fake_sdk, settings):
    settings.WAQ_ANTHROPIC_MODEL = ""
    settings.WAQ_ANTHROPIC_EFFORT = ""
    classify.classify_text("hello", "Test Project")
    request = fake_sdk.requests[0]
    assert request["model"] == "claude-opus-5-6"
    assert request["output_config"]["effort"] == "low"


# ------------------------------------------------------------- review fixes


def test_autostop_is_on_before_any_external_call(bot, monkeypatch):
    """The third negative reply: by the time the bot answers, the autostop is
    already committed - and it stays on even if the worker dies mid-reply."""
    _negatives(2)
    seen = []

    class WorkerKilled(BaseException):
        pass

    def reply_post(sender, payload):
        seen.append(
            (
                WaqSettings.objects.get(pk=1).autostop_active,
                WaqEvent.objects.filter(kind=WaqEvent.KIND_NEGATIVE_REPLY).count(),
            )
        )
        raise WorkerKilled()

    monkeypatch.setattr(tasks, "post_message", reply_post)
    lead = waiting_lead()
    with pytest.raises(WorkerKilled):
        tasks.process_reply(lead.id, button("waq:no"))
    assert seen == [(True, 3)]
    assert WaqSettings.load().autostop_active is True
    assert bot.bitrix == []  # Bitrix comes after the reply; never reached here


def test_manual_stop_pressed_just_before_the_reply_wins(bot, monkeypatch):
    real_reply_text = tasks._reply_text

    def text_then_stop(cfg, lead, label):
        WaqSettings.objects.filter(pk=1).update(enabled=False)
        return real_reply_text(cfg, lead, label)

    monkeypatch.setattr(tasks, "_reply_text", text_then_stop)
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bot.graph.calls == []
    assert bot.bitrix[-1][1]["fields"]["COMMENT"].endswith("ответ клиенту не отправлен: ручной стоп")


def test_who_reply_is_dropped_if_the_dialogue_closed_meanwhile(bot, llm, monkeypatch):
    llm.label = classify.WHO
    real_reply_text = tasks._reply_text

    def text_after_another_message_closed_it(cfg, lead, label):
        # A "yes" button processed in parallel has just qualified the lead.
        WaqLead.objects.filter(pk=lead.pk).update(state=WaqLead.STATE_QUALIFIED)
        return real_reply_text(cfg, lead, label)

    monkeypatch.setattr(tasks, "_reply_text", text_after_another_message_closed_it)
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("who is this?"))
    assert bot.graph.calls == []
    assert bot.open_line == []
    assert bot.bitrix[-1][1]["fields"]["COMMENT"] == "AI: спросил „кто это“ · ответ клиенту не отправлен: диалог уже закрыт"


def test_who_sets_replied_at(bot, llm):
    llm.label = classify.WHO
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("who is this?"))
    lead.refresh_from_db()
    assert lead.replied_at is not None
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


def test_first_reply_time_is_kept(bot, llm):
    llm.label = classify.WHO
    lead = waiting_lead()
    tasks.process_reply(lead.id, text_message("who is this?", message_id="wamid.T1"))
    lead.refresh_from_db()
    first = lead.replied_at
    tasks.process_reply(lead.id, button("waq:yes", message_id="wamid.B9"))
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.replied_at == first


def test_waq_tasks_and_beat_use_their_own_queue(settings):
    assert tasks.QUEUE == "waq"
    for task in (tasks.send_confirmation, tasks.run_schedule, tasks.process_reply):
        assert task.queue == "waq"
    assert settings.CELERY_BEAT_SCHEDULE["waq-run-schedule"]["options"]["queue"] == "waq"
    assert "waq" in [queue.name for queue in settings.CELERY_QUEUES]


def test_compose_has_a_waq_worker_and_keeps_the_others():
    from pathlib import Path

    import yaml
    from django.conf import settings as django_settings

    compose = yaml.safe_load(Path(django_settings.BASE_DIR, "docker-compose.photon.yml").read_text())
    services = compose["services"]
    waq = services["worker-waq"]
    assert waq["environment"]["CELERY_QUEUE"] == "waq"
    assert waq["environment"]["CELERY_CONCURRENCY"] == "1"
    assert waq["command"] == "/start-celeryworker"
    assert services["worker-misc"]["environment"]["CELERY_QUEUE"] == "bitrix,default,bitbot,olx,waweb"
    assert services["worker-waba"]["environment"]["CELERY_QUEUE"] == "waba,waba_messages"


# ------------------------------------------------- button recognition (payload first)


def test_buttons_are_recognized_by_payload_whatever_their_text(bot, fake_sdk):
    yes_lead = waiting_lead()
    no_lead = waiting_lead(phone="+15550100004")
    assert tasks.process_reply(yes_lead.id, button("waq:yes", text="Any Label 1")) == "qualified"
    assert tasks.process_reply(no_lead.id, button("waq:no", message_id="wamid.B2", text="Any Label 2")) == "not_lead"
    assert fake_sdk.requests == []  # no LLM for a recognized button


def test_unknown_payload_falls_back_to_the_configured_texts(bot, fake_sdk):
    bot.cfg.button_yes_texts = "Test Yes Label\nTest Yes Alt"
    bot.cfg.button_no_texts = "Test No Label"
    bot.cfg.save()
    yes_lead = waiting_lead()
    no_lead = waiting_lead(phone="+15550100005")
    assert tasks.process_reply(yes_lead.id, button("legacy-payload", text="  test yes alt ")) == "qualified"
    assert tasks.process_reply(no_lead.id, button("legacy-payload", message_id="wamid.B3", text="Test No Label")) == "not_lead"
    yes_lead.refresh_from_db()
    assert yes_lead.outcome_source == "button"
    assert fake_sdk.requests == []


def test_unrecognized_button_goes_to_the_llm_as_text(bot, fake_sdk):
    fake_sdk.answer = "WHO"
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, button("legacy-payload", text="Unknown Label")) == "who"
    assert len(fake_sdk.requests) == 1
    assert "Unknown Label" in fake_sdk.requests[0]["messages"][0]["content"]


def test_default_button_texts_are_empty(db):
    from separator.waq.models import WaqSettings as Settings

    fresh = Settings()
    assert fresh.button_yes_texts == "" and fresh.button_no_texts == ""
    # With nothing configured, a text-only match is impossible: only payloads count.
    assert classify.classify_local({"type": "button", "text": "Yes", "payload": ""}) == (None, None)


def test_text_configured_as_both_yes_and_no_is_not_trusted():
    message = {"type": "button", "text": "Same", "payload": "other"}
    assert classify.classify_local(message, "Same", "Same") == (None, None)


def test_autostop_share_counts_attempts_not_only_confirmed_sends(bot):
    """5 confirmations attempted in 24h (timeouts: no sent_at), 2 negatives = 40%."""
    for i in range(4):
        make_lead(
            phone=f"+1555010{5000 + i}",
            state=WaqLead.STATE_CONFIRMATION_UNKNOWN,
            confirmation_attempted_at=timezone.now(),
        )
    _negatives(1)
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:no"))
    settings_row = WaqSettings.load()
    assert settings_row.autostop_active is True
    assert "2 negative replies to 5 confirmations" in settings_row.autostop_reason


def test_reply_to_a_lead_whose_post_never_finished_is_handled(bot):
    """The worker died after Meta delivered the template: state is still
    `received`, but the attempt is on record - the customer's tap counts."""
    lead = make_lead(confirmation_attempted_at=timezone.now() - timedelta(minutes=2))
    assert lead.state == WaqLead.STATE_RECEIVED
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED


@pytest.mark.parametrize(
    "state",
    [WaqLead.STATE_BLOCKED, WaqLead.STATE_FAILED, WaqLead.STATE_NO_ANSWER, WaqLead.STATE_STOPPED],
)
def test_closed_leads_ignore_replies_even_with_an_attempt(bot, state):
    lead = make_lead(state=state, confirmation_attempted_at=timezone.now())
    assert tasks.process_reply(lead.id, button("waq:yes")) == "not waiting"
    assert bot.graph.calls == []


def test_received_lead_without_an_attempt_is_not_waiting(bot):
    lead = make_lead()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "not waiting"


# ------------------------------------------- reply queued before no_answer (race)


def _ts(moment):
    return str(int(moment.timestamp()))


def _no_answer_lead(cut_off, **overrides):
    values = {
        "state": WaqLead.STATE_CONFIRMATION_SENT,
        "confirmation_attempted_at": timezone.now() - timedelta(hours=25),
        "confirmation_sent_at": timezone.now() - timedelta(hours=25),
    }
    values.update(overrides)
    lead = make_lead(**values)
    # The scheduler runs between the hook queuing the reply and its processing.
    tasks.run_schedule()
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER and lead.no_answer_at is not None
    return lead


def test_reply_sent_before_no_answer_still_qualifies(bot):
    sent = timezone.now() - timedelta(minutes=1)
    lead = _no_answer_lead(sent)
    message = {**button("waq:yes"), "timestamp": _ts(sent)}
    assert tasks.process_reply(lead.id, message) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert lead.no_answer_at is None
    assert sent_texts(bot.graph) == ["QUAL-TEXT"]


def test_stop_sent_before_no_answer_still_opts_out(bot, llm):
    llm.label = classify.STOP
    sent = timezone.now() - timedelta(minutes=1)
    lead = _no_answer_lead(sent)
    assert tasks.process_reply(lead.id, {**text_message("stop"), "timestamp": _ts(sent)}) == "stopped"
    assert WaqPhone.objects.get(phone=CUSTOMER).opted_out is True


def test_reply_sent_after_no_answer_is_not_handled(bot):
    lead = _no_answer_lead(timezone.now())
    later = timezone.now() + timedelta(minutes=1)
    assert tasks.process_reply(lead.id, {**button("waq:yes"), "timestamp": _ts(later)}) == "not waiting"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_NO_ANSWER
    assert bot.graph.calls == []


def test_reply_without_a_timestamp_after_no_answer_is_not_handled(bot):
    lead = _no_answer_lead(timezone.now())
    assert tasks.process_reply(lead.id, button("waq:yes")) == "not waiting"


# ------------------------------------------------------------ per-campaign flows


@pytest.fixture()
def flow(bot):
    """A flow with its own texts, stage and responsible; the global ones stay set."""
    from .conftest import make_flow

    # The template's button labels (fictional), first line = the label.
    bot.cfg.button_yes_texts = "Test Yes Label\nyes"
    bot.cfg.button_no_texts = "Test No Label"
    bot.cfg.save()
    return make_flow(
        reply_clarify="FLOW-CLARIFY {{1}}",
        project_fallback="Flow Project Fallback",
        qualified_stage_id="C1:FLOW_STAGE",
        responsible_user_id=5,
        reply_qual="FLOW-QUAL",
        reply_qual_question="FLOW-QUESTION",
        reply_bot="FLOW-BOT",
        reply_not_me="FLOW-NOTME",
        reply_stop="FLOW-STOP",
        reply_who="FLOW-WHO {{1}}",
        reply_company="FLOW-COMPANY",
    )


def flow_waiting_lead(flow, **overrides):
    return waiting_lead(campaign_id=flow.campaign_id, flow=flow, **overrides)


def deal_updates(bot):
    return [data for method, data in bot.bitrix if method == "crm.deal.update"]


def test_flow_yes_button_uses_the_flow_stage_responsible_and_text(bot, flow):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert sent_texts(bot.graph) == ["FLOW-QUAL"]
    assert bot.open_line[0]["args"][1:3] == [CUSTOMER, "FLOW-QUAL"]
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]
    assert bot.bitrix[-1][1]["fields"]["COMMENT"] == "AI: КВАЛ · подтвердил заявку · Test Project · test_form"


def test_flow_without_a_responsible_changes_only_the_stage(bot, flow):
    flow.responsible_user_id = None
    flow.save()
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE"}}]


def test_flow_no_button_does_not_update_the_deal(bot, flow):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, button("waq:no")) == "not_lead"
    assert sent_texts(bot.graph) == ["FLOW-NOTME"]
    assert deal_updates(bot) == []
    assert bot.bitrix == [("crm.timeline.comment.add", comment_payload(lead, "AI: НЕ ЛИД · нажал кнопку «нет»"))]


def test_flow_question_qualifies_with_the_flow_stage(bot, flow, llm):
    llm.label = classify.QUAL_QUESTION
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("what is the payment plan?")) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert sent_texts(bot.graph) == ["FLOW-QUESTION"]
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]


def test_flow_bot_question_gets_the_flow_reply_and_keeps_waiting(bot, flow, llm):
    llm.label = classify.BOT
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("are you a bot?")) == "bot"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.replied_at is not None
    assert sent_texts(bot.graph) == ["FLOW-BOT"]
    assert deal_updates(bot) == []
    comment = bot.bitrix[-1][1]["fields"]["COMMENT"]
    assert comment == "AI: спросил, не бот ли · Test Project · test_form"
    assert "КВАЛ" not in comment


def test_flow_bot_question_then_yes_still_qualifies(bot, flow, llm):
    llm.label = classify.BOT
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, text_message("are you a bot?"))
    assert tasks.process_reply(lead.id, button("waq:yes", message_id="wamid.B2")) == "qualified"
    assert sent_texts(bot.graph) == ["FLOW-BOT", "FLOW-QUAL"]
    assert len(deal_updates(bot)) == 1


@pytest.mark.parametrize("mtype", ["audio", "voice", "image", "video", "document"])
def test_flow_media_gets_the_clarify_and_no_deal_change(bot, flow, llm, mtype):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, {"id": f"wamid.FM-{mtype}", "type": mtype}) == "clarified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.replied_at is not None
    assert lead.clarify_sent_at is not None
    assert llm.seen == []
    assert [call["payload"]["type"] for call in bot.graph.calls] == ["interactive"]
    assert deal_updates(bot) == []
    assert bot.bitrix == [("crm.timeline.comment.add", comment_payload(lead, "AI: не понял ответ · переспросил"))]


@pytest.mark.parametrize(
    "label, project, expected",
    [
        (classify.WHO, "", "FLOW-WHO Flow Project Fallback"),
        (classify.WHO, "Test Project", "FLOW-WHO Test Project"),
        (classify.COMPANY, "", "FLOW-COMPANY"),
    ],
)
def test_flow_who_and_company_reply_without_a_deal_update(bot, flow, llm, label, project, expected):
    llm.label = label
    lead = flow_waiting_lead(flow, project=project)
    tasks.process_reply(lead.id, text_message("who is this?"))
    assert sent_texts(bot.graph) == [expected]
    assert deal_updates(bot) == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT


@pytest.mark.parametrize(
    "field, message, label",
    [
        ("reply_qual", button("waq:yes"), None),
        ("reply_not_me", button("waq:no"), None),
        ("reply_bot", text_message("bot?"), classify.BOT),
        ("reply_who", text_message("who?"), classify.WHO),
        ("reply_company", text_message("which agency?"), classify.COMPANY),
        ("reply_stop", text_message("stop"), classify.STOP),
        ("reply_qual_question", text_message("price?"), classify.QUAL_QUESTION),
    ],
)
def test_flow_empty_reply_sends_nothing_and_never_the_global_text(bot, flow, llm, field, message, label):
    setattr(flow, field, "")
    flow.save()
    if label:
        llm.label = label
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, message)
    assert sent_texts(bot.graph) == []
    assert bot.open_line == []


def test_flow_empty_qual_reply_still_moves_the_deal(bot, flow):
    flow.reply_qual = ""
    flow.save()
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert sent_texts(bot.graph) == []
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]


def test_flow_reply_follows_the_flow_switch_not_the_global_one(bot, flow):
    bot.cfg.enabled = False
    bot.cfg.save()
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert sent_texts(bot.graph) == ["FLOW-QUAL"]


def test_flow_off_suppresses_the_reply_but_not_the_deal_actions(bot, flow):
    flow.enabled = False
    flow.save()
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert sent_texts(bot.graph) == []
    assert len(deal_updates(bot)) == 1
    assert bot.bitrix[-1][1]["fields"]["COMMENT"].endswith("ответ клиенту не отправлен: ручной стоп")


def test_lead_whose_flow_was_deleted_gets_no_reply_and_no_deal_change(bot):
    lead = waiting_lead(campaign_id="90000000002")
    tasks.process_reply(lead.id, button("waq:yes"))
    assert sent_texts(bot.graph) == []
    assert deal_updates(bot) == []


@pytest.mark.parametrize(
    "message, label, text, comment_part",
    [
        (button("waq:yes"), None, "QUAL-TEXT", "подтвердил заявку"),
        (text_message("are you a bot?"), classify.BOT, "BOT-TEXT", "спросил, не бот ли"),
        ({"id": "wamid.GM", "type": "audio"}, None, "QUAL-TEXT", "медиа, не расшифровано"),
    ],
)
def test_lead_without_a_flow_is_unchanged_when_flows_exist(bot, flow, llm, message, label, text, comment_part):
    if label:
        llm.label = label
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, message) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert sent_texts(bot.graph) == [text]
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C0:TEST_STAGE", "ASSIGNED_BY_ID": 77}}]
    assert bot.bitrix[-1][1]["fields"]["COMMENT"].startswith("AI: КВАЛ · " + comment_part)


# --------------------------------------------------------- one clarify (flow only)

CLARIFY_COMMENT = "AI: не понял ответ · переспросил"
CLARIFY_AGAIN_COMMENT = "AI: повторно не понял · посмотреть вручную"
CLARIFY_OFF_COMMENT = "AI: не понял ответ · посмотреть вручную"


@pytest.fixture()
def notified(monkeypatch):
    from separator.waq import notify

    sent = []
    monkeypatch.setattr(notify, "notify", lambda lead, kind, text: sent.append((lead.deal_id, kind, text)))
    return sent


def comments_of(bot):
    return [data["fields"]["COMMENT"] for method, data in bot.bitrix if method == "crm.timeline.comment.add"]


def interactive_tap(payload, title, message_id="wamid.I1"):
    """A tap on a button of our interactive message, as slimmed by the hook."""
    return {"id": message_id, "type": "interactive", "text": title, "payload": payload}


def test_flow_unsure_text_gets_one_clarify_with_the_template_buttons(bot, flow, llm, notified):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm maybe")) == "clarified"

    assert bot.graph.calls == [
        {
            "endpoint": "test-phone-id-1/messages",
            "method": "post",
            "payload": {
                "messaging_product": "whatsapp",
                "to": CUSTOMER.lstrip("+"),
                "type": "interactive",
                "interactive": {
                    "type": "button",
                    "body": {"text": "FLOW-CLARIFY Test Project"},
                    "action": {
                        "buttons": [
                            {"type": "reply", "reply": {"id": "waq:yes", "title": "Test Yes Label"}},
                            {"type": "reply", "reply": {"id": "waq:no", "title": "Test No Label"}},
                        ]
                    },
                },
            },
        }
    ]
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.clarify_sent_at is not None
    assert deal_updates(bot) == []
    assert bot.bitrix == [("crm.timeline.comment.add", comment_payload(lead, CLARIFY_COMMENT))]
    # The operator sees the clarify in the open line, like every other bot reply.
    assert bot.open_line[0]["args"][1:3] == [CUSTOMER, "FLOW-CLARIFY Test Project"]
    assert bot.open_line[0]["countdown"] == 20 and bot.open_line[0]["kwargs"] == {"manager_id": 0}
    # A model "not sure" in a flow is handled, not an outage: no alert, no notification.
    assert bot.alerts == []
    assert notified == []


def test_flow_clarify_uses_the_flow_project_fallback(bot, flow, llm):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow, project="")
    tasks.process_reply(lead.id, text_message("hmm"))
    assert bot.graph.calls[0]["payload"]["interactive"]["body"] == {"text": "FLOW-CLARIFY Flow Project Fallback"}


@pytest.mark.parametrize("mtype", ["sticker", "location", "contacts", "unsupported"])
def test_flow_ignored_types_get_the_clarify(bot, flow, llm, mtype):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, {"id": f"wamid.IG-{mtype}", "type": mtype}) == "clarified"
    assert llm.seen == []
    assert len(bot.graph.calls) == 1
    assert comments_of(bot) == [CLARIFY_COMMENT]


def test_flow_reaction_is_not_an_answer_and_gets_no_clarify(bot, flow, llm):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, {"id": "wamid.R1", "type": "reaction"}) == "ignored"
    lead.refresh_from_db()
    assert lead.clarify_sent_at is None
    assert bot.graph.calls == [] and bot.bitrix == []


def test_flow_second_unclear_reply_sends_nothing_and_asks_a_person(bot, flow, llm, notified):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm", message_id="wamid.U1")) == "clarified"
    assert tasks.process_reply(lead.id, {"id": "wamid.U2", "type": "image"}) == "unclear_again"

    assert len(bot.graph.calls) == 1
    assert len(bot.open_line) == 1
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert deal_updates(bot) == []
    assert comments_of(bot) == [CLARIFY_COMMENT, CLARIFY_AGAIN_COMMENT]
    assert notified == [(lead.deal_id, "unclear", "AI: повторно не понял ответ · Test Project")]


def test_flow_clarify_already_sent_is_never_repeated(bot, flow, llm, notified):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow, clarify_sent_at=timezone.now() - timedelta(minutes=5))
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear_again"
    assert bot.graph.calls == [] and bot.open_line == []
    assert comments_of(bot) == [CLARIFY_AGAIN_COMMENT]
    assert len(notified) == 1


def test_flow_without_a_clarify_text_sends_nothing(bot, flow, llm, notified):
    flow.reply_clarify = ""
    flow.save()
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert bot.graph.calls == [] and bot.open_line == []
    lead.refresh_from_db()
    assert lead.clarify_sent_at is None
    assert comments_of(bot) == [CLARIFY_OFF_COMMENT]
    assert notified == []


@pytest.mark.parametrize(
    "yes_texts, no_texts",
    [("", "Test No Label"), ("Test Yes Label", ""), ("A label longer than twenty", "Test No Label")],
)
def test_flow_clarify_without_usable_button_labels_is_not_sent(bot, flow, llm, yes_texts, no_texts):
    bot.cfg.button_yes_texts = yes_texts
    bot.cfg.button_no_texts = no_texts
    bot.cfg.save()
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert bot.graph.calls == []
    assert comments_of(bot) == [CLARIFY_OFF_COMMENT]
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_MISCONFIGURED).count() == 1


@pytest.mark.parametrize(
    "payload, title, result, state, stage_moved",
    [
        ("waq:yes", "Test Yes Label", "qualified", WaqLead.STATE_QUALIFIED, True),
        ("waq:no", "Test No Label", "not_lead", WaqLead.STATE_NOT_LEAD, False),
    ],
)
def test_flow_tap_on_the_clarify_buttons_works_like_the_template_buttons(
    bot, flow, llm, payload, title, result, state, stage_moved
):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, text_message("hmm"))
    assert tasks.process_reply(lead.id, interactive_tap(payload, title)) == result
    lead.refresh_from_db()
    assert lead.state == state
    assert lead.outcome_source == "button"
    assert len(llm.seen) == 1  # the tap never goes to the model
    assert (len(deal_updates(bot)) == 1) is stage_moved


def test_flow_claude_unavailable_sends_no_clarify(bot, flow):
    # No ANTHROPIC_API_KEY: an outage, not an unclear reply.
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hello")) == "unclassified"
    assert bot.graph.calls == []
    lead.refresh_from_db()
    assert lead.clarify_sent_at is None
    assert comments_of(bot) == ["AI: не классифицировано"]
    assert len(bot.alerts) == 1


def test_flow_clarify_send_failure_is_recorded_alerted_and_not_retried(bot, flow, llm, notified):
    bot.graph.error = "test graph failure"
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert len(bot.graph.calls) == 1  # one attempt, no retry
    lead.refresh_from_db()
    # Review fix 5: the attempt is marked before the POST and stays marked.
    assert lead.clarify_sent_at is not None
    assert bot.open_line == []
    assert comments_of(bot) == ["AI: не понял ответ · переспрос не отправлен: ошибка отправки"]
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_REPLY_ERROR).count() == 1
    assert len(bot.alerts) == 1
    assert str(lead.deal_id) in bot.alerts[0]
    assert notified == []


def test_flow_clarify_follows_the_flow_switch(bot, flow, llm):
    flow.enabled = False
    flow.save()
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert bot.graph.calls == []
    lead.refresh_from_db()
    assert lead.clarify_sent_at is None
    assert comments_of(bot) == ["AI: не понял ответ · переспрос не отправлен: ручной стоп"]


def test_flow_clarify_goes_only_to_the_test_numbers(bot, flow, llm):
    flow.test_phones = "+15550100009"
    flow.save()
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert bot.graph.calls == []
    assert comments_of(bot) == ["AI: не понял ответ · переспрос не отправлен: номер не в списке тестовых"]

    flow.test_phones = CUSTOMER
    flow.save()
    other = flow_waiting_lead(flow, phone=CUSTOMER, deal_id=lead.deal_id + 500000)
    assert tasks.process_reply(other.id, text_message("hmm", message_id="wamid.T2")) == "clarified"


@pytest.mark.parametrize(
    "message, label, result",
    [
        (text_message("hmm"), classify.UNSURE, "unclassified"),
        ({"id": "wamid.ST", "type": "sticker"}, None, "ignored"),
    ],
)
def test_lead_without_a_flow_never_gets_a_clarify(bot, flow, llm, message, label, result):
    if label:
        llm.label = label
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, message) == result
    assert bot.graph.calls == []
    lead.refresh_from_db()
    assert lead.clarify_sent_at is None


# ------------------------------------------ responsible after the qualification


def bitrix_methods(bot):
    return [method for method, _ in bot.bitrix]


def test_flow_qual_reassigns_the_contact_before_the_deal(bot, flow):
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert bitrix_methods(bot) == ["crm.deal.get", "crm.contact.update", "crm.deal.update", "crm.timeline.comment.add"]
    assert bot.bitrix[0][1] == {"id": lead.deal_id}
    assert bot.bitrix[1][1] == {"id": "501", "fields": {"ASSIGNED_BY_ID": 5}}
    # One deal update: the stage and the responsible together.
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]
    assert comments_of(bot) == ["AI: КВАЛ · подтвердил заявку · Test Project · test_form"]
    assert bot.alerts == []


@pytest.mark.parametrize("contact_id", [None, "0", ""])
def test_flow_deal_without_a_contact_is_still_updated(bot, flow, contact_id):
    bot.deal["CONTACT_ID"] = contact_id
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert "crm.contact.update" not in bitrix_methods(bot)
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]
    assert comments_of(bot) == ["AI: КВАЛ · подтвердил заявку · Test Project · test_form · контакт не переназначен"]
    assert len(bot.alerts) == 1 and str(lead.deal_id) in bot.alerts[0]


@pytest.mark.parametrize("failing_method", ["crm.contact.update", "crm.deal.get"])
def test_flow_contact_failure_still_updates_the_deal(bot, flow, failing_method):
    bot.failing.add(failing_method)
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert deal_updates(bot) == [{"id": lead.deal_id, "fields": {"STAGE_ID": "C1:FLOW_STAGE", "ASSIGNED_BY_ID": 5}}]
    assert comments_of(bot)[-1].endswith(" · контакт не переназначен")
    assert len(bot.alerts) == 1
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_BITRIX_ERROR).count() == 1


def test_flow_without_a_responsible_leaves_the_contact_alone(bot, flow):
    flow.responsible_user_id = None
    flow.save()
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bitrix_methods(bot) == ["crm.deal.update", "crm.timeline.comment.add"]
    assert comments_of(bot) == ["AI: КВАЛ · подтвердил заявку · Test Project · test_form"]


def test_lead_without_a_flow_never_touches_the_contact(bot, flow):
    lead = waiting_lead()
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bitrix_methods(bot) == ["crm.deal.update", "crm.timeline.comment.add"]


# ------------------------------------------------------- review fixes (2, 4)


def test_flow_clarify_keeps_its_wamid_for_the_quoted_reply(bot, flow, llm):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "clarified"
    lead.refresh_from_db()
    # The fake Graph answers the first call with wamid.TEST1.
    assert lead.clarify_wamid == "wamid.TEST1"


@pytest.mark.parametrize("junk", ["n/a", "   ", "TBD\nnone"])
def test_flow_clarify_with_test_phones_of_junk_is_sent_to_nobody(bot, flow, llm, junk):
    flow.test_phones = junk
    flow.save()
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm")) == "unclear"
    assert bot.graph.calls == []
    assert comments_of(bot) == ["AI: не понял ответ · переспрос не отправлен: номер не в списке тестовых"]


def test_flow_replies_still_go_after_the_number_left_the_test_list(bot, flow):
    # The template went out under the test list; the number was removed later.
    # The customer opened the window by answering: the replies still go out.
    flow.test_phones = CUSTOMER
    flow.save()
    lead = flow_waiting_lead(flow)
    flow.test_phones = "+15550100009"
    flow.save()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert sent_texts(bot.graph) == ["FLOW-QUAL"]


# ------------------------------------------------ review fixes (5, 6, 7)


def test_flow_clarify_is_marked_before_the_post(bot, flow, llm):
    """Review fix 5: the attempt is recorded (and committed) before Graph is
    called - a lost answer or a dead worker never leads to a second clarify."""
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    seen = []
    from separator.waba import utils as waba_utils

    real = waba_utils.call_api

    def checking_call_api(*args, **kwargs):
        seen.append(WaqLead.objects.get(pk=lead.id).clarify_sent_at)
        return real(*args, **kwargs)

    waba_utils.call_api = checking_call_api
    try:
        assert tasks.process_reply(lead.id, text_message("hmm")) == "clarified"
    finally:
        waba_utils.call_api = real
    assert len(seen) == 1 and seen[0] is not None


def test_flow_clarify_with_a_lost_answer_is_never_sent_again(bot, flow, llm, notified):
    # Meta may have delivered it (timeout / 5xx): one attempt per lead, ever.
    bot.graph.error = "test timeout"
    bot.graph.status = 503
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, text_message("hmm", message_id="wamid.L1")) == "unclear"
    bot.graph.error = None
    assert tasks.process_reply(lead.id, {"id": "wamid.L2", "type": "image"}) == "unclear_again"
    assert tasks.process_reply(lead.id, text_message("hmm?", message_id="wamid.L3")) == "unclear_again"
    assert len(bot.graph.calls) == 1
    assert comments_of(bot)[0] == "AI: не понял ответ · переспрос не отправлен: ошибка отправки"
    assert comments_of(bot)[1:] == [CLARIFY_AGAIN_COMMENT, CLARIFY_AGAIN_COMMENT]


@pytest.mark.parametrize("how", ["raises", "result_false", "no_result"])
def test_flow_deal_update_failure_is_flagged_alerted_and_notified(bot, flow, notified, how):
    """Review fix 6: the qualification stands (reply sent, lead qualified), but
    a person is told that the stage was not changed; nothing is retried."""
    if how == "raises":
        bot.failing.add("crm.deal.update")
    else:
        bot.answers["crm.deal.update"] = {"result": False} if how == "result_false" else {"error": "x"}
    lead = flow_waiting_lead(flow)
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_QUALIFIED
    assert sent_texts(bot.graph) == ["FLOW-QUAL"]
    assert len(deal_updates(bot)) == 1  # one attempt, no retry
    assert comments_of(bot) == [
        "AI: КВАЛ · стадия НЕ изменена: ошибка Битрикса · подтвердил заявку · Test Project · test_form"
    ]
    assert notified == [(lead.deal_id, "deal_not_updated", "AI: КВАЛ, но стадия не изменена · Test Project")]
    assert len(bot.alerts) == 1 and str(lead.deal_id) in bot.alerts[0]
    events = WaqEvent.objects.filter(kind=WaqEvent.KIND_BITRIX_ERROR)
    assert [event.data["error"].split(":")[0] for event in events] == ["crm.deal.update"]


def test_flow_deal_update_failure_after_the_contact_keeps_both_notes(bot, flow, notified):
    bot.failing.add("crm.deal.update")
    lead = flow_waiting_lead(flow, project="")
    tasks.process_reply(lead.id, button("waq:yes"))
    assert bitrix_methods(bot)[:3] == ["crm.deal.get", "crm.contact.update", "crm.deal.update"]
    assert comments_of(bot) == ["AI: КВАЛ · стадия НЕ изменена: ошибка Битрикса · подтвердил заявку · test_form"]
    assert notified == [(lead.deal_id, "deal_not_updated", "AI: КВАЛ, но стадия не изменена · —")]


def test_lead_without_a_flow_deal_update_failure_is_handled_as_before(bot, notified):
    bot.failing.add("crm.deal.update")
    lead = waiting_lead()
    assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
    assert comments_of(bot) == ["AI: КВАЛ · подтвердил заявку · Test Project · test_form"]
    assert bot.alerts == [] and notified == []
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_BITRIX_ERROR).count() == 1


def test_every_inbound_message_moves_last_inbound_at(bot, flow, llm):
    """Review fix 7: replied_at is the first answer, last_inbound_at the latest."""
    llm.label = classify.WHO
    lead = flow_waiting_lead(flow)
    tasks.process_reply(lead.id, text_message("who?", message_id="wamid.W1"))
    lead.refresh_from_db()
    first_reply, first_inbound = lead.replied_at, lead.last_inbound_at
    assert first_inbound is not None
    WaqLead.objects.filter(pk=lead.id).update(
        replied_at=first_reply - timedelta(hours=2), last_inbound_at=first_inbound - timedelta(hours=2)
    )
    tasks.process_reply(lead.id, text_message("which company?", message_id="wamid.W2"))
    lead.refresh_from_db()
    assert lead.replied_at == first_reply - timedelta(hours=2)
    assert lead.last_inbound_at > first_inbound - timedelta(minutes=1)
