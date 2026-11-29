"""The deal's dialogue comment (transcript.py): queued after each journal row,
rendered from the journal, added once and then updated in place, never a
second comment on a transient error, no customer text in logs or events.
All names, numbers and texts are fictional."""

import logging
from datetime import datetime, timedelta, timezone as dt_timezone
from types import SimpleNamespace

import pytest

from separator.waq import tasks, transcript
from separator.waq.gate import KIND_CONFIRMATION, gate
from separator.waq.models import WaqEvent, WaqMessage

from .conftest import make_lead

pytestmark = pytest.mark.django_db

SECRET_TEXT = "Test customer question 4711"


def at(day, hour, minute):
    """A UTC moment; shown in the comment in Dubai time (UTC+4)."""
    return datetime(2026, 11, day, hour, minute, tzinfo=dt_timezone.utc)


def message(lead, direction, kind, msg_type, text, when, wamid):
    row = WaqMessage.objects.create(
        lead=lead,
        deal_id=lead.deal_id,
        direction=direction,
        kind=kind,
        msg_type=msg_type,
        text=text,
        wamid=wamid,
    )
    WaqMessage.objects.filter(pk=row.pk).update(created_at=when)
    return row


def template_row(lead, when=None):
    return message(
        lead,
        "out",
        "template",
        "template",
        "Hello, we got your request about Test Project.\n[Yes, please] [No, not me]",
        when or at(29, 21, 15),
        f"wamid.T{lead.id}",
    )


@pytest.fixture
def bitrix(cfg, monkeypatch):
    """A fake Bitrix with a comment store. `errors[method]` raises,
    `answers[method]` replaces the answer, `lose_add_answer` stores the comment
    and then raises (the answer was lost)."""
    from separator.bitrix import crest

    state = SimpleNamespace(
        calls=[], users=[], errors={}, answers={}, comments={}, next_id=900, lose_add_answer=False,
        hide_lost_add=False, page=50,
    )
    monkeypatch.setattr(tasks, "_app_instance", lambda cfg: SimpleNamespace(id="app-instance-1"))

    def fake_call_method(app, method, data=None, **kw):
        state.calls.append((method, data))
        state.users.append(kw.get("b24_user_id"))
        assert kw.get("timeout") == transcript.BITRIX_TIMEOUT_SECONDS
        if method in state.errors:
            raise state.errors[method]
        if method in state.answers:
            return state.answers[method]
        if method == "crm.timeline.comment.add":
            state.next_id += 1
            if not state.hide_lost_add:
                state.comments[state.next_id] = (data["fields"]["ENTITY_ID"], data["fields"]["COMMENT"])
            if state.lose_add_answer:
                raise TimeoutError("test answer lost")
            return {"result": state.next_id}
        if method == "crm.timeline.comment.update":
            if data["id"] not in state.comments:
                raise crest_error(400, "NOT_FOUND")
            state.comments[data["id"]] = (data["ownerId"], data["fields"]["COMMENT"])
            return {"result": data["id"]}
        if method == "crm.timeline.comment.list":
            deal = data["filter"]["ENTITY_ID"]
            items = [
                {"ID": str(cid), "COMMENT": text}
                for cid, (entity, text) in sorted(state.comments.items())
                if entity == deal
            ]
            start = data.get("start", 0)
            answer = {"result": items[start : start + state.page], "total": len(items)}
            if start + state.page < len(items):
                answer["next"] = start + state.page
            return answer
        return {"result": True}

    monkeypatch.setattr(crest, "call_method", fake_call_method)
    return state


def crest_error(status, code=None):
    # The shape crest.call_method raises: the response, then the request (with
    # customer text) after " method: ".
    response = f'{{"error":"{code}","error_description":"Test"}}' if code else "{}"
    return Exception(
        f"Failed to call bitrix: portal.example.test status {status}, response: {response} "
        f"method: crm.timeline.comment.update data:{{'COMMENT': '\"error\":\"NOT_FOUND\" {SECRET_TEXT}'}}"
    )


def resume():
    """Lift the pause a failed Bitrix call sets (as PAUSE_SECONDS passing would)."""
    from django.core.cache import cache

    cache.delete(transcript.PAUSE_KEY)


def settle(lead):
    """Let ADD_SETTLE_SECONDS pass after an unanswered add."""
    event = transcript_event(lead)
    event.data["add_attempted_at"] = "2000-01-01T00:00:00+00:00"
    event.save()


def methods(bitrix):
    return [method for method, _ in bitrix.calls]


def transcript_event(lead):
    return WaqEvent.objects.get(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT)


# --------------------------------------------------------------------- queueing


def test_every_journal_row_queues_its_lead(cfg, graph, django_capture_on_commit_callbacks, transcript_queued):
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).sent
    assert WaqMessage.objects.filter(lead=lead).count() == 1
    assert transcript_queued == [lead.id]


def test_a_failed_journal_write_queues_nothing(cfg, graph, django_capture_on_commit_callbacks, transcript_queued, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("test journal failure")

    monkeypatch.setattr(WaqMessage.objects, "bulk_create", broken)
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).sent
    assert transcript_queued == []


def test_a_broken_broker_never_reaches_the_bot(cfg, graph, django_capture_on_commit_callbacks, monkeypatch):
    def broker_down(lead_id, retry=True):
        raise ConnectionError("test broker down")

    monkeypatch.setattr(transcript, "_publish", broker_down)
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).sent
    assert WaqMessage.objects.filter(lead=lead).count() == 1


# -------------------------------------------------------------------- rendering


def test_render_shows_the_whole_dialogue_in_dubai_time(cfg):
    lead = make_lead()
    template_row(lead)
    message(lead, "in", "inbound", "button", "Yes, please", at(29, 21, 20), "wamid.I1")
    message(lead, "out", "reply", "text", "Test bot answer", at(29, 21, 21), "wamid.R1")
    message(lead, "in", "inbound", "image", "", at(29, 21, 30), "wamid.I2")
    message(lead, "out", "clarify", "interactive", "Test clarify\n[Yes] [No]", at(29, 21, 31), "wamid.C1")
    message(lead, "in", "inbound", "location", "", at(29, 21, 40), "wamid.I3")

    text = transcript.render(list(WaqMessage.objects.filter(lead=lead).order_by("created_at", "id")))
    assert text == "\n\n".join(
        [
            transcript.HEADER,
            "30.11 01:15 Бот → клиенту, шаблон\nHello, we got your request about Test Project.\n[Yes, please] [No, not me]",
            "30.11 01:20 Клиент, кнопка\nYes, please",
            "30.11 01:21 Бот → клиенту\nTest bot answer",
            "30.11 01:30 Клиент, фото\n(без текста)",
            "30.11 01:31 Бот → клиенту, переспрос\nTest clarify\n[Yes] [No]",
            "30.11 01:40 Клиент, location\n(без текста)",
        ]
    )


def test_a_long_dialogue_keeps_the_template_and_its_latest_messages(cfg, monkeypatch):
    monkeypatch.setattr(transcript, "MAX_COMMENT", 500)
    lead = make_lead()
    template_row(lead, at(29, 20, 0))
    for index in range(20):
        message(lead, "in", "inbound", "text", f"Test message {index:02d}", at(29, 21, index), f"wamid.L{index}")
    text = transcript.render(list(WaqMessage.objects.filter(lead=lead).order_by("created_at", "id")))
    assert len(text) <= 500
    assert text.startswith(f"{transcript.HEADER}\n\n30.11 00:00 Бот → клиенту, шаблон\nHello")
    assert transcript.CUT_NOTE in text
    assert text.endswith("Test message 19")
    assert "Test message 00" not in text


def test_huge_messages_are_cut_to_the_limit(cfg, monkeypatch):
    monkeypatch.setattr(transcript, "MAX_COMMENT", 400)
    lead = make_lead()
    message(lead, "out", "template", "template", "t" * 1000, at(29, 21, 0), "wamid.H0")
    message(lead, "in", "inbound", "text", "x" * 1000, at(29, 21, 1), "wamid.H1")
    text = transcript.render(list(WaqMessage.objects.filter(lead=lead).order_by("created_at", "id")))
    assert len(text) <= 400
    assert transcript.CUT_NOTE in text
    assert "ttt" in text and "xxx" in text


def test_a_single_huge_message_is_cut_too(cfg, monkeypatch):
    monkeypatch.setattr(transcript, "MAX_COMMENT", 400)
    lead = make_lead()
    message(lead, "out", "template", "template", "t" * 1000, at(29, 21, 0), "wamid.H0")
    text = transcript.render(list(WaqMessage.objects.filter(lead=lead)))
    assert len(text) <= 400


# ------------------------------------------------------------------------- sync


def test_first_sync_adds_one_comment_to_the_deal(cfg, bitrix):
    lead = make_lead()
    template_row(lead)

    assert transcript.sync(lead.id) == transcript.ADDED

    assert methods(bitrix) == ["crm.timeline.comment.list", "crm.timeline.comment.add"]
    _, data = bitrix.calls[-1]
    assert data["fields"]["ENTITY_TYPE"] == "deal"
    assert data["fields"]["ENTITY_ID"] == lead.deal_id
    assert "Hello, we got your request about Test Project." in data["fields"]["COMMENT"]
    event = transcript_event(lead)
    assert event.data["comment_id"] == 901
    assert event.data["deal_id"] == lead.deal_id


def test_same_text_is_not_sent_again(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    assert transcript.sync(lead.id) == transcript.UNCHANGED
    assert len(bitrix.calls) == 2


def test_a_new_message_updates_the_same_comment(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "button", "Yes, please", at(29, 21, 20), "wamid.I1")

    assert transcript.sync(lead.id) == transcript.UPDATED

    method, data = bitrix.calls[-1]
    assert method == "crm.timeline.comment.update"
    assert data["id"] == 901
    assert (data["ownerTypeId"], data["ownerId"]) == (2, lead.deal_id)
    assert data["fields"]["COMMENT"].endswith("30.11 01:20 Клиент, кнопка\nYes, please")
    assert WaqEvent.objects.filter(lead=lead, kind=WaqEvent.KIND_TRANSCRIPT).count() == 1
    assert len(bitrix.comments) == 1


def test_a_new_id_from_bitrix_is_kept(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "text", "Test reply", at(29, 21, 20), "wamid.I1")
    bitrix.answers["crm.timeline.comment.update"] = {"result": 777}
    transcript.sync(lead.id)
    assert transcript_event(lead).data["comment_id"] == 777


@pytest.mark.parametrize("answer", [{}, {"result": 0}, {"result": None}, {"result": "x"}, {"result": True}, None])
def test_an_update_without_an_id_is_not_taken_as_done(cfg, bitrix, answer):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "text", "Test reply", at(29, 21, 20), "wamid.I1")
    bitrix.answers["crm.timeline.comment.update"] = answer
    assert transcript.sync(lead.id) == transcript.RETRY
    del bitrix.answers["crm.timeline.comment.update"]
    assert transcript.sync(lead.id) == transcript.UPDATED


def test_a_deleted_comment_gets_a_new_one(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    bitrix.comments.clear()  # a manager deleted it
    message(lead, "in", "inbound", "text", "Test reply", at(29, 21, 20), "wamid.I1")

    assert transcript.sync(lead.id) == transcript.ADDED

    assert methods(bitrix)[2:] == [
        "crm.timeline.comment.update",
        "crm.timeline.comment.list",
        "crm.timeline.comment.add",
    ]
    assert transcript_event(lead).data["comment_id"] == 902
    assert list(bitrix.comments) == [902]


@pytest.mark.parametrize("code", ["ACCESS_DENIED", "ADDING_DISABLED", "OWNER_NOT_FOUND", None])
def test_any_other_refusal_never_adds_a_second_comment(cfg, bitrix, code, caplog):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "text", SECRET_TEXT, at(29, 21, 20), "wamid.I1")
    bitrix.errors["crm.timeline.comment.update"] = crest_error(400, code)

    with caplog.at_level(logging.INFO):
        assert transcript.sync(lead.id) == transcript.FAILED

    assert methods(bitrix).count("crm.timeline.comment.add") == 1
    assert len(bitrix.comments) == 1
    failure = WaqEvent.objects.get(lead=lead, kind=WaqEvent.KIND_BITRIX_ERROR)
    assert failure.data["error"] == f"transcript update: Exception (HTTP 400) {code or 'no code'}"
    assert SECRET_TEXT not in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        crest_error(500),
        crest_error(401),
        crest_error(404, "NOT_FOUND"),
        TimeoutError("test timeout"),
        Exception(f"Unauthorized error: {SECRET_TEXT}"),
    ],
)
def test_a_transient_update_error_never_adds_a_second_comment(cfg, bitrix, error, caplog):
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "text", SECRET_TEXT, at(29, 21, 20), "wamid.I1")
    bitrix.errors["crm.timeline.comment.update"] = error

    with caplog.at_level(logging.INFO):
        assert transcript.sync(lead.id) == transcript.RETRY

    assert methods(bitrix).count("crm.timeline.comment.add") == 1
    failure = WaqEvent.objects.get(lead=lead, kind=WaqEvent.KIND_BITRIX_ERROR)
    assert failure.data["error"].startswith("transcript update: ")
    assert SECRET_TEXT not in str(failure.data)
    assert SECRET_TEXT not in caplog.text
    # The hash is not moved on: the next sync tries again.
    del bitrix.errors["crm.timeline.comment.update"]
    resume()
    assert transcript.sync(lead.id) == transcript.UPDATED


def test_a_sick_bitrix_pauses_every_sync(cfg, bitrix):
    lead = make_lead()
    other = make_lead()
    template_row(lead)
    template_row(other)
    bitrix.errors["crm.timeline.comment.list"] = TimeoutError("test timeout")
    assert transcript.sync(lead.id) == transcript.RETRY
    calls = len(bitrix.calls)

    assert transcript.sync(other.id) == transcript.RETRY
    assert len(bitrix.calls) == calls  # no Bitrix call during the pause

    del bitrix.errors["crm.timeline.comment.list"]
    resume()
    assert transcript.sync(other.id) == transcript.ADDED


def test_a_refusal_of_one_request_does_not_pause_the_others(cfg, bitrix):
    lead = make_lead()
    other = make_lead()
    template_row(lead)
    template_row(other)
    bitrix.errors["crm.timeline.comment.add"] = crest_error(400, "OWNER_NOT_FOUND")
    assert transcript.sync(lead.id) == transcript.RETRY
    del bitrix.errors["crm.timeline.comment.add"]
    assert transcript.sync(other.id) == transcript.ADDED


def test_a_lost_add_answer_is_adopted_not_duplicated(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    bitrix.lose_add_answer = True
    assert transcript.sync(lead.id) == transcript.RETRY
    bitrix.lose_add_answer = False
    resume()
    message(lead, "in", "inbound", "text", "Test reply", at(29, 21, 20), "wamid.I1")

    assert transcript.sync(lead.id) == transcript.UPDATED

    assert methods(bitrix).count("crm.timeline.comment.add") == 1
    assert list(bitrix.comments) == [901]
    assert bitrix.comments[901][1].endswith("Test reply")
    assert transcript_event(lead).data["comment_id"] == 901


def test_an_add_that_lands_late_is_waited_for_not_duplicated(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    # The add timed out and Bitrix has not shown the comment yet.
    bitrix.lose_add_answer = True
    bitrix.hide_lost_add = True
    assert transcript.sync(lead.id) == transcript.RETRY
    bitrix.lose_add_answer = False
    bitrix.hide_lost_add = False
    resume()

    assert transcript.sync(lead.id) == transcript.RETRY  # within ADD_SETTLE_SECONDS: no second add
    assert methods(bitrix).count("crm.timeline.comment.add") == 1

    settle(lead)
    assert transcript.sync(lead.id) == transcript.ADDED
    assert methods(bitrix).count("crm.timeline.comment.add") == 2


def test_our_comment_is_found_on_a_later_page(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    bitrix.page = 2
    for cid in range(100, 105):
        bitrix.comments[cid] = (lead.deal_id, f"Test manager note {cid}")
    bitrix.comments[200] = (lead.deal_id, transcript.HEADER + "\n\nold text")
    assert transcript.sync(lead.id) == transcript.UPDATED
    assert transcript_event(lead).data["comment_id"] == 200
    assert "crm.timeline.comment.add" not in methods(bitrix)


def test_a_deal_with_many_comments_still_gets_ours(cfg, bitrix, monkeypatch):
    monkeypatch.setattr(transcript, "MAX_LIST_PAGES", 2)
    lead = make_lead()
    template_row(lead)
    bitrix.page = 2
    for cid in range(100, 110):
        bitrix.comments[cid] = (lead.deal_id, f"Test manager note {cid}")
    assert transcript.sync(lead.id) == transcript.ADDED
    assert methods(bitrix).count("crm.timeline.comment.list") == 2


def test_every_call_of_a_deal_goes_as_one_bitrix_user(cfg, bitrix, monkeypatch):
    seen = []

    def pick(appinstance, stored):
        seen.append(stored)
        return stored or 7

    monkeypatch.setattr(transcript, "_rest_user_id", pick)
    lead = make_lead()
    template_row(lead)
    transcript.sync(lead.id)
    message(lead, "in", "inbound", "text", "Test reply", at(29, 21, 20), "wamid.I1")
    transcript.sync(lead.id)
    assert set(bitrix.users) == {7}
    assert seen == [None, 7]  # the author is kept and asked for again
    assert transcript_event(lead).data["b24_user_id"] == 7


def test_the_rest_user_is_the_stored_author_else_the_first_admin(cfg):
    from separator.bitrix.models import AppInstance, Bitrix, Credential, User

    portal = Bitrix.objects.create(domain="portal.example.test", member_id="test-member")
    app_instance = AppInstance.objects.create(portal=portal, auth_status="L")
    plain = User.objects.create(bitrix=portal, user_id=5, admin=False)
    first = User.objects.create(bitrix=portal, user_id=9, admin=True)
    second = User.objects.create(bitrix=portal, user_id=3, admin=True)
    tokenless = User.objects.create(bitrix=portal, user_id=4, admin=True)
    for user in (plain, first, second):
        Credential.objects.create(app_instance=app_instance, user=user, access_token="test", refresh_token="test")

    assert transcript._rest_user_id(app_instance, None) == first.id
    assert transcript._rest_user_id(app_instance, second.id) == second.id
    assert transcript._rest_user_id(app_instance, 999999) == first.id
    assert transcript._rest_user_id(app_instance, tokenless.id) == first.id  # no token any more
    assert transcript._rest_user_id(SimpleNamespace(id="no-portal"), None) is None


@pytest.mark.parametrize("answer", [{}, None, {"result": None}, {"error": "TEST"}])
def test_a_list_answer_without_a_list_adds_nothing(cfg, bitrix, answer):
    lead = make_lead()
    template_row(lead)
    bitrix.answers["crm.timeline.comment.list"] = answer
    assert transcript.sync(lead.id) == transcript.RETRY
    assert "crm.timeline.comment.add" not in methods(bitrix)


def test_a_failed_save_is_adopted_not_duplicated(cfg, bitrix, monkeypatch):
    lead = make_lead()
    template_row(lead)
    real_save = transcript._save

    def broken_save(*args, **kwargs):
        raise RuntimeError("test save failure")

    monkeypatch.setattr(transcript, "_save", broken_save)
    assert transcript.sync(lead.id) == transcript.RETRY
    monkeypatch.setattr(transcript, "_save", real_save)
    settle(lead)

    assert transcript.sync(lead.id) == transcript.UPDATED
    assert list(bitrix.comments) == [901]


def test_an_adopted_comment_that_is_gone_gets_one_new_comment(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    # The list still shows ours, the update says it is gone: no loop, one add.
    bitrix.answers["crm.timeline.comment.list"] = {"result": [{"ID": "555", "COMMENT": transcript.HEADER}]}
    assert transcript.sync(lead.id) == transcript.ADDED
    assert methods(bitrix) == [
        "crm.timeline.comment.list",
        "crm.timeline.comment.update",
        "crm.timeline.comment.add",
    ]


def test_other_comments_of_the_deal_are_not_ours(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    bitrix.comments[100] = (lead.deal_id, "AI: не классифицировано")
    bitrix.comments[101] = (lead.deal_id + 1, transcript.HEADER)  # another deal
    assert transcript.sync(lead.id) == transcript.ADDED
    assert transcript_event(lead).data["comment_id"] == 901


def test_a_failed_list_adds_nothing(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    bitrix.errors["crm.timeline.comment.list"] = TimeoutError("test timeout")
    assert transcript.sync(lead.id) == transcript.RETRY
    assert "crm.timeline.comment.add" not in methods(bitrix)


def test_a_failed_add_is_retried_without_customer_text_anywhere(cfg, bitrix, caplog):
    lead = make_lead()
    message(lead, "in", "inbound", "text", SECRET_TEXT, at(29, 21, 20), "wamid.I1")
    bitrix.errors["crm.timeline.comment.add"] = Exception(
        f"Failed to call bitrix: portal.example.test status 400, response: {{}} data:{SECRET_TEXT}"
    )

    with caplog.at_level(logging.INFO):
        assert transcript.sync(lead.id) == transcript.RETRY

    failure = WaqEvent.objects.get(lead=lead, kind=WaqEvent.KIND_BITRIX_ERROR)
    assert failure.data["error"] == "transcript add: Exception (HTTP 400)"
    assert SECRET_TEXT not in caplog.text
    assert not transcript_event(lead).data.get("comment_id")  # only the add attempt is marked


def test_an_add_without_an_id_is_retried(cfg, bitrix):
    lead = make_lead()
    template_row(lead)
    bitrix.answers["crm.timeline.comment.add"] = {"result": True}
    assert transcript.sync(lead.id) == transcript.RETRY
    assert not transcript_event(lead).data.get("comment_id")  # only the add attempt is marked


def test_no_bitrix_line_is_a_failure(cfg, monkeypatch):
    monkeypatch.setattr(tasks, "_app_instance", lambda cfg: None)
    lead = make_lead()
    template_row(lead)
    assert transcript.sync(lead.id) == transcript.FAILED
    assert WaqEvent.objects.filter(lead=lead, kind=WaqEvent.KIND_BITRIX_ERROR).exists()


def test_nothing_to_sync(cfg, bitrix):
    lead = make_lead()
    assert transcript.sync(lead.id) == transcript.SKIPPED
    assert transcript.sync(999999) == transcript.SKIPPED
    assert bitrix.calls == []


def test_only_the_leads_own_rows(cfg, bitrix):
    lead = make_lead()
    other = make_lead()
    template_row(lead)
    message(other, "in", "inbound", "text", "Test other customer", at(29, 21, 20), "wamid.O1")
    transcript.sync(lead.id)
    _, data = bitrix.calls[-1]
    assert "Test other customer" not in data["fields"]["COMMENT"]


def test_the_error_code_is_read_from_the_response_only():
    assert transcript._bitrix_error_code(crest_error(400, "ACCESS_DENIED")) == "ACCESS_DENIED"
    # The request part carries '"error":"NOT_FOUND"' in customer text: ignored.
    assert transcript._bitrix_error_code(crest_error(400)) is None


# ------------------------------------------------------------------- resync


def test_stale_leads_are_the_ones_behind_their_journal(cfg, bitrix):
    from django.utils import timezone

    now = timezone.now()
    synced = make_lead()
    behind = make_lead()
    never = make_lead()
    old = make_lead()
    for lead in (synced, behind, never):
        message(lead, "out", "template", "template", "Test template", now, f"wamid.T{lead.id}")
    message(old, "out", "template", "template", "Test template", now - timedelta(days=8), "wamid.OLD")
    transcript.sync(synced.id)
    transcript.sync(behind.id)
    message(behind, "in", "inbound", "text", "Test reply", now, "wamid.B1")

    assert transcript.stale_lead_ids(now) == sorted([behind.id, never.id], reverse=True)


def test_run_schedule_queues_stale_leads_without_retries(cfg, bitrix, transcript_queued):
    from django.utils import timezone

    lead = make_lead()
    message(lead, "out", "template", "template", "Test template", timezone.now(), "wamid.T1")
    tasks.run_schedule()
    assert transcript_queued == [(lead.id, "no retry")]


def test_run_schedule_queues_at_most_a_batch_and_stops_on_a_sick_broker(cfg, monkeypatch):
    published = []
    monkeypatch.setattr(transcript, "stale_lead_ids", lambda now: list(range(100, 150)))

    monkeypatch.setattr(transcript, "_publish", lambda lead_id, retry=True: published.append(lead_id))
    tasks.run_schedule()
    assert published == list(range(100, 100 + transcript.MAX_RESYNC_PER_RUN))

    published.clear()

    def sick(lead_id, retry=True):
        published.append(lead_id)
        raise ConnectionError("test broker down")

    monkeypatch.setattr(transcript, "_publish", sick)
    tasks.run_schedule()
    assert published == [100]


def test_a_broken_resync_never_breaks_the_schedule(cfg, monkeypatch):
    def broken(now):
        raise RuntimeError("test resync failure")

    monkeypatch.setattr(transcript, "stale_lead_ids", broken)
    assert isinstance(tasks.run_schedule(), dict)


# ------------------------------------------------------------------------- task


def test_the_task_retries_a_retry_result(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(transcript, "sync", lambda lead_id: calls.append(lead_id) or transcript.RETRY)
    tasks.sync_transcript.apply(args=[5])
    assert calls == [5] * (1 + len(tasks.TRANSCRIPT_RETRY_SECONDS))


def test_the_task_does_not_retry_other_results(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(transcript, "sync", lambda lead_id: calls.append(lead_id) or transcript.FAILED)
    tasks.sync_transcript.apply(args=[5])
    assert calls == [5]


def test_a_sweep_task_does_not_retry(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(transcript, "sync", lambda lead_id: calls.append(lead_id) or transcript.RETRY)
    tasks.sync_transcript.apply(args=[5, False])
    assert calls == [5]


def test_a_direct_call_never_retries(cfg, monkeypatch):
    monkeypatch.setattr(transcript, "sync", lambda lead_id: transcript.RETRY)
    assert tasks.sync_transcript(5) == transcript.RETRY
