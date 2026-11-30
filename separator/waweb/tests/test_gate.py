import logging

import pytest
from rest_framework.test import APIClient

from separator.waweb import gate
from separator.waweb.models import Session

from .conftest import ALLOWED, ALLOWED_2, OWN, SECRET_TEXT, STRANGER, history_event, history_message, jid, upsert

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------- numbers


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("+968 9810 9533", "96898109533"),
        ("+1 (555) 010-0001", "15550100001"),
        ("00971 50 123 4567", "971501234567"),
        ("15550100001", "15550100001"),
        ("tel: 15550100001 ext", "15550100001"),
        ("", ""),
        (None, ""),
        ("no digits", ""),
    ],
)
def test_digits(raw, expected):
    assert gate.digits(raw) == expected


@pytest.mark.parametrize(
    "key, expected",
    [
        ({"remoteJid": jid(ALLOWED)}, ALLOWED),
        ({"remoteJid": f"{ALLOWED}@c.us"}, ALLOWED),
        ({"remoteJid": f"{ALLOWED}:12@s.whatsapp.net"}, ALLOWED),
        # LID-addressed chat: the phone is in remoteJidAlt
        ({"remoteJid": "123456789012345@lid", "remoteJidAlt": jid(ALLOWED), "addressingMode": "lid"}, ALLOWED),
        ({"remoteJid": "123456789012345@lid", "remoteJidAlt": jid(ALLOWED)}, ALLOWED),
        # LID without a phone: no number
        ({"remoteJid": "123456789012345@lid", "addressingMode": "lid"}, None),
        ({"remoteJid": "120363000000000000@g.us", "participant": jid(ALLOWED)}, None),
        ({"remoteJid": "status@broadcast", "participant": jid(ALLOWED)}, None),
        ({"remoteJid": "1764496800@broadcast"}, None),
        ({"remoteJid": "120363000000000001@newsletter"}, None),
        ({"remoteJid": "abc@s.whatsapp.net"}, None),
        ({"remoteJid": ""}, None),
        ({}, None),
        (None, None),
    ],
)
def test_peer_number(key, expected):
    assert gate.peer_number(key) == expected


# ------------------------------------------------------------ live events


def test_allowed_chat_is_queued_redacted(session, queued):
    event = upsert(session, jid(ALLOWED))
    assert gate.handle(event) == gate.QUEUED
    assert len(queued) == 1
    call = queued[0]
    assert call["task"] == "event_processor"
    assert call["args"] == [event]
    assert call["options"]["argsrepr"] == "(redacted)"
    assert call["options"]["kwargsrepr"] == "{}"


def test_own_outgoing_message_to_allowed_chat_passes(session, queued):
    assert gate.handle(upsert(session, jid(ALLOWED), from_me=True)) == gate.QUEUED
    assert gate.handle(upsert(session, jid(ALLOWED), from_me=True, event="send.message")) == gate.QUEUED
    assert len(queued) == 2


@pytest.mark.parametrize(
    "remote, extra",
    [
        (jid(STRANGER), {}),
        ("120363000000000000@g.us", {"participant": jid(ALLOWED)}),
        ("status@broadcast", {"participant": jid(ALLOWED)}),
        ("1764496800@broadcast", {}),
        ("120363000000000001@newsletter", {}),
        ("123456789012345@lid", {"addressingMode": "lid"}),
        (jid(OWN), {}),
    ],
)
def test_other_chats_never_reach_the_queue(session, queued, caplog, remote, extra):
    caplog.set_level(logging.DEBUG)
    for event_name in ("messages.upsert", "send.message"):
        for from_me in (False, True):
            assert gate.handle(upsert(session, remote, from_me=from_me, event=event_name, **extra)) == gate.DROPPED
    assert queued == []
    assert SECRET_TEXT not in caplog.text
    assert STRANGER not in caplog.text


def test_lid_chat_with_allowed_phone_passes(session, queued):
    event = upsert(session, "123456789012345@lid", remoteJidAlt=jid(ALLOWED), addressingMode="lid")
    assert gate.handle(event) == gate.QUEUED
    assert len(queued) == 1


def test_dry_run_queues_nothing_and_counts(session, queued, fake_redis, caplog):
    caplog.set_level(logging.DEBUG)
    session.filter_mode = Session.FILTER_DRY_RUN
    session.save()
    assert gate.handle(upsert(session, jid(ALLOWED))) == gate.COUNTED
    assert gate.handle(upsert(session, jid(STRANGER))) == gate.COUNTED
    assert gate.handle(upsert(session, "120363000000000000@g.us")) == gate.COUNTED
    assert queued == []
    day = next(iter(fake_redis.data)).split(":")[3]
    assert gate.counters(session.session, day) == {
        "live:allowed": 1,
        "live:denied": 2,
        "history:allowed": 0,
        "history:denied": 0,
    }
    for key in fake_redis.data:
        assert ALLOWED not in key and STRANGER not in key
        assert fake_redis.ttl[key] == gate.COUNTER_TTL_SECONDS
    assert SECRET_TEXT not in caplog.text


def test_filter_on_counts_too(session, fake_redis):
    gate.handle(upsert(session, jid(ALLOWED)))
    gate.handle(upsert(session, jid(STRANGER)))
    values = {key.rsplit(":", 2)[-2] + ":" + key.rsplit(":", 1)[-1]: v for key, v in fake_redis.data.items()}
    assert values == {"live:allowed": 1, "live:denied": 1}


def test_connection_update_always_passes(session, queued):
    for mode in (Session.FILTER_ON, Session.FILTER_DRY_RUN, Session.FILTER_OFF):
        session.filter_mode = mode
        session.save()
        event = {"event": "connection.update", "instance": str(session.session), "data": {"state": "close"}}
        assert gate.handle(event) == gate.QUEUED
    assert [call["task"] for call in queued] == ["event_processor"] * 3
    assert all(call["options"]["argsrepr"] == "(redacted)" for call in queued)


def test_off_keeps_the_old_behaviour_except_history(session, queued):
    session.filter_mode = Session.FILTER_OFF
    session.save()
    assert gate.handle(upsert(session, jid(STRANGER))) == gate.QUEUED
    assert gate.handle(upsert(session, "120363000000000000@g.us")) == gate.QUEUED
    assert gate.handle(history_event(session, [history_message(jid(STRANGER))])) == gate.IGNORED
    assert [call["task"] for call in queued] == ["event_processor", "event_processor"]


def test_new_sessions_start_in_dry_run(server):
    assert Session.objects.create(server=server).filter_mode == Session.FILTER_DRY_RUN


def test_unknown_instance_and_other_events_are_dropped(session, queued):
    event = upsert(session, jid(ALLOWED))
    event["instance"] = "00000000-0000-0000-0000-000000000000"
    assert gate.handle(event) == gate.DROPPED
    event["instance"] = "not-a-uuid"
    assert gate.handle(event) == gate.DROPPED
    assert gate.handle({"event": "contacts.upsert", "instance": str(session.session), "data": {}}) == gate.IGNORED
    assert gate.handle(["not", "a", "dict"]) == gate.IGNORED
    assert queued == []


def test_oversized_inline_media_is_not_carried_through_the_queue(session, queued, monkeypatch):
    monkeypatch.setattr(gate, "MAX_INLINE_BASE64", 10)
    event = upsert(session, jid(ALLOWED))
    event["data"]["message"] = {"imageMessage": {"mimetype": "image/jpeg"}, "base64": "A" * 11}
    assert gate.handle(event) == gate.QUEUED
    assert "base64" not in queued[0]["args"][0]["data"]["message"]
    small = upsert(session, jid(ALLOWED))
    small["data"]["message"] = {"imageMessage": {"mimetype": "image/jpeg"}, "base64": "A" * 10}
    gate.handle(small)
    assert queued[1]["args"][0]["data"]["message"]["base64"] == "A" * 10


# ---------------------------------------------------------------- history


def test_history_batch_is_filtered_and_slimmed(session, queued, fake_redis):
    batch = [
        history_message(jid(ALLOWED), text="Hello from the allowed customer", msg_id="H1"),
        history_message(jid(STRANGER), msg_id="H2"),
        history_message("120363000000000000@g.us", msg_id="H3", participant=jid(ALLOWED)),
        history_message("status@broadcast", msg_id="H4"),
        history_message("123456789012345@lid", msg_id="H5"),
        history_message(jid(ALLOWED_2), text="Reply of the broker", from_me=True, msg_id="H6"),
        history_message("123456789012345@lid", text="Lid with phone", msg_id="H7", remoteJidAlt=jid(ALLOWED)),
    ]
    assert gate.handle(history_event(session, batch)) == gate.QUEUED
    assert len(queued) == 1
    call = queued[0]
    assert call["task"] == "store_history"
    assert call["options"]["argsrepr"] == "(redacted)"
    session_pk, items = call["args"]
    assert session_pk == session.pk
    assert items == [
        {"id": "H1", "phone": ALLOWED, "from_me": False, "ts": 1764496800, "text": "Hello from the allowed customer"},
        {"id": "H6", "phone": ALLOWED_2, "from_me": True, "ts": 1764496800, "text": "Reply of the broker"},
        {"id": "H7", "phone": ALLOWED, "from_me": False, "ts": 1764496800, "text": "Lid with phone"},
    ]
    assert SECRET_TEXT not in repr(call)
    day = next(iter(fake_redis.data)).split(":")[3]
    assert gate.counters(session.session, day)["history:allowed"] == 3
    assert gate.counters(session.session, day)["history:denied"] == 4


def test_history_in_dry_run_keeps_only_the_allowed(session, queued, fake_redis):
    # The history comes once, at the link: a dry run keeps the allowed part.
    session.filter_mode = Session.FILTER_DRY_RUN
    session.save()
    batch = [history_message(jid(ALLOWED), msg_id="H1"), history_message(jid(STRANGER), msg_id="H2")]
    assert gate.handle(history_event(session, batch)) == gate.QUEUED
    call, = queued
    assert call["task"] == "store_history"
    assert call["options"]["argsrepr"] == "(redacted)"
    assert [item["id"] for item in call["args"][1]] == ["H1"]
    assert STRANGER not in repr(call)
    day = next(iter(fake_redis.data)).split(":")[3]
    assert gate.counters(session.session, day)["history:allowed"] == 1
    assert gate.counters(session.session, day)["history:denied"] == 1


def test_history_without_allowed_messages_queues_nothing(session, queued):
    assert gate.handle(history_event(session, [history_message(jid(STRANGER))])) == gate.COUNTED
    assert gate.handle(history_event(session, [])) == gate.COUNTED
    assert gate.handle(history_event(session, "junk")) == gate.COUNTED
    assert queued == []


def test_big_history_is_queued_in_chunks(session, queued, monkeypatch):
    monkeypatch.setattr(gate, "HISTORY_CHUNK", 2)
    batch = [history_message(jid(ALLOWED), msg_id=f"H{i}") for i in range(5)]
    gate.handle(history_event(session, batch))
    assert [len(call["args"][1]) for call in queued] == [2, 2, 1]


@pytest.mark.parametrize(
    "msg_type, message, expected",
    [
        ("conversation", {"conversation": "Hi"}, "Hi"),
        ("extendedTextMessage", {"extendedTextMessage": {"text": "Link"}}, "Link"),
        ("imageMessage", {"imageMessage": {"caption": "Plan"}}, "[фото] Plan"),
        ("imageMessage", {"imageMessage": {}}, "[фото]"),
        ("documentMessage", {"documentMessage": {"fileName": "brochure.pdf"}}, "[документ: brochure.pdf]"),
        ("documentMessage", {"documentMessage": {}}, "[документ]"),
        ("audioMessage", {"audioMessage": {"ptt": True}}, "[голосовое]"),
        ("audioMessage", {"audioMessage": {"ptt": False}}, "[аудио]"),
        ("videoMessage", {"videoMessage": {"caption": "Tour"}}, "[видео] Tour"),
        ("stickerMessage", {"stickerMessage": {}}, "[стикер]"),
        ("locationMessage", {"locationMessage": {}}, "[геолокация]"),
        ("contactMessage", {"contactMessage": {"displayName": "Agent"}}, "[контакт: Agent]"),
        ("reactionMessage", {"reactionMessage": {"text": "+"}}, "[реакция +]"),
        (
            "ephemeralMessage",
            {"ephemeralMessage": {"message": {"extendedTextMessage": {"text": "Inner"}}}},
            "Inner",
        ),
        ("protocolMessage", {"protocolMessage": {"type": 0}}, None),
        ("senderKeyDistributionMessage", {}, None),
        ("buttonsResponseMessage", {"buttonsResponseMessage": {}}, "[buttonsResponseMessage]"),
    ],
)
def test_history_text(msg_type, message, expected):
    assert gate.history_text(msg_type, message) == expected


# ------------------------------------------------------------------- view


def test_view_runs_the_gate(session, queued, user):
    client = APIClient()
    client.force_authenticate(user=user)
    assert client.post("/api/waweb/", upsert(session, jid(STRANGER)), format="json").status_code == 200
    assert queued == []
    assert client.post("/api/waweb/", upsert(session, jid(ALLOWED)), format="json").status_code == 200
    assert len(queued) == 1


def test_view_failure_logs_no_event_and_asks_for_a_retry(session, queued, user, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    def broken(event_data):
        raise RuntimeError(f"database down while handling {event_data}")

    monkeypatch.setattr(gate, "handle", broken)
    client = APIClient()
    client.force_authenticate(user=user)
    response = client.post("/api/waweb/", upsert(session, jid(ALLOWED)), format="json")
    assert response.status_code == 503
    assert "RuntimeError" in caplog.text
    assert SECRET_TEXT not in caplog.text
    assert ALLOWED not in caplog.text


def test_view_refuses_anonymous_callers(session, queued, monkeypatch):
    import socket

    def no_dns(name):
        raise socket.gaierror("no dns in tests")

    monkeypatch.setattr(socket, "gethostbyname", no_dns)
    response = APIClient().post("/api/waweb/", upsert(session, jid(ALLOWED)), format="json")
    assert response.status_code in (401, 403)
    assert queued == []
