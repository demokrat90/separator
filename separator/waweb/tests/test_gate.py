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
        # the chat type is judged on the original remoteJid, before remoteJidAlt
        ({"remoteJid": "120363000000000000@g.us", "remoteJidAlt": jid(ALLOWED), "addressingMode": "lid"}, None),
        ({"remoteJid": "status@broadcast", "remoteJidAlt": jid(ALLOWED), "addressingMode": "lid"}, None),
        ({"remoteJid": "120363000000000001@newsletter", "remoteJidAlt": jid(ALLOWED)}, None),
        # remoteJidAlt only for a LID chat; a phone remoteJid is never replaced
        ({"remoteJid": jid(STRANGER), "remoteJidAlt": jid(ALLOWED), "addressingMode": "lid"}, STRANGER),
        ({"remoteJid": "123456789012345@lid", "remoteJidAlt": "999999999999@lid"}, None),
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
    event["apikey"] = "instance-key"
    assert gate.handle(event) == gate.QUEUED
    assert len(queued) == 1
    call = queued[0]
    assert call["task"] == "event_processor"
    queued_event = call["args"][0]
    assert queued_event["data"]["_peer"] == ALLOWED  # the checked number goes to the worker
    assert "apikey" not in queued_event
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
        "history:lid_unresolved": 0,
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


def test_connection_update_passes_for_a_known_session_slimmed(session, queued):
    for mode in (Session.FILTER_ON, Session.FILTER_DRY_RUN, Session.FILTER_OFF):
        session.filter_mode = mode
        session.save()
        event = {
            "event": "connection.update",
            "instance": str(session.session),
            "data": {
                "state": "open",
                "wuid": jid(OWN),
                "statusReason": 200,
                "profileName": SECRET_TEXT,
                "extra": {"number": STRANGER},
            },
            "apikey": "instance-key",
            "sender": jid(OWN),
        }
        assert gate.handle(event) == gate.QUEUED
    assert [call["task"] for call in queued] == ["event_processor"] * 3
    assert all(call["options"]["argsrepr"] == "(redacted)" for call in queued)
    assert queued[0]["args"] == [
        {
            "event": "connection.update",
            "instance": str(session.session),
            "data": {"state": "open", "wuid": jid(OWN), "statusReason": 200},
        }
    ]


def test_connection_update_of_an_unknown_session_is_dropped(session, queued):
    event = {"event": "connection.update", "instance": "00000000-0000-0000-0000-000000000000", "data": {"state": "open"}}
    assert gate.handle(event) == gate.DROPPED
    event["instance"] = "not-a-uuid"
    assert gate.handle(event) == gate.DROPPED
    bad_state = {"event": "connection.update", "instance": str(session.session), "data": {"state": SECRET_TEXT}}
    assert gate.handle(bad_state) == gate.DROPPED
    junk_wuid = {"event": "connection.update", "instance": str(session.session), "data": {"state": "open", "wuid": SECRET_TEXT}}
    assert gate.handle(junk_wuid) == gate.QUEUED
    assert queued[0]["args"][0]["data"] == {"state": "open"}


def test_off_accepts_no_message_event(session, queued):
    # "off" = switched off: only the connection state passes.
    session.filter_mode = Session.FILTER_OFF
    session.groups_ignore = False
    session.save()
    events = [
        upsert(session, jid(ALLOWED)),
        upsert(session, jid(STRANGER)),
        upsert(session, jid(ALLOWED), event="send.message", from_me=True),
        upsert(session, "120363000000000000@g.us", remoteJidAlt=jid(ALLOWED)),
        upsert(session, "status@broadcast"),
        history_event(session, [history_message(jid(ALLOWED))]),
    ]
    for event in events:
        assert gate.handle(event) == gate.DROPPED
    assert queued == []
    connection = {"event": "connection.update", "instance": str(session.session), "data": {"state": "close"}}
    assert gate.handle(connection) == gate.QUEUED
    assert [call["task"] for call in queued] == ["event_processor"]


def test_no_customer_number_goes_into_sql(session, queued):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as live:
        gate.handle(upsert(session, jid(STRANGER)))
        gate.handle(upsert(session, jid(ALLOWED)))
        gate.handle(history_event(session, [history_message(jid(STRANGER)), history_message(jid(ALLOWED), msg_id="H2")]))
    sql = " ".join(query["sql"] for query in live.captured_queries)
    assert STRANGER not in sql
    assert ALLOWED not in sql
    # one load of the list for the session, then memory
    assert sum("waweb_allowedphone" in query["sql"] for query in live.captured_queries) == 1


def test_stale_list_lets_nothing_through(session, queued, settings):
    from datetime import timedelta

    from django.utils import timezone

    settings.WAWEB_WHITELIST_MAX_AGE = 3600
    Session.objects.filter(pk=session.pk).update(allowed_refreshed_at=timezone.now() - timedelta(seconds=3601))
    assert gate.handle(upsert(session, jid(ALLOWED))) == gate.DROPPED
    assert gate.handle(history_event(session, [history_message(jid(ALLOWED))])) == gate.COUNTED
    Session.objects.filter(pk=session.pk).update(allowed_refreshed_at=None)
    assert gate.handle(upsert(session, jid(ALLOWED))) == gate.DROPPED
    assert queued == []


def test_broken_history_message_is_skipped_not_the_batch(session, queued):
    broken = history_message(jid(ALLOWED), msg_id="H2")
    broken["messageType"] = "imageMessage"
    broken["message"] = {"imageMessage": {"caption": 12345}}  # not a string
    batch = [history_message(jid(ALLOWED), msg_id="H1"), broken, "junk", history_message(jid(ALLOWED), msg_id="H3")]
    assert gate.handle(history_event(session, batch)) == gate.QUEUED
    assert [item["id"] for item in queued[0]["args"][1]] == ["H1", "H3"]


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
    event["data"]["messageType"] = "imageMessage"
    event["data"]["message"] = {"imageMessage": {"mimetype": "image/jpeg"}, "base64": "A" * 11}
    assert gate.handle(event) == gate.QUEUED
    assert "base64" not in queued[0]["args"][0]["data"]["message"]
    small = upsert(session, jid(ALLOWED))
    small["data"]["messageType"] = "imageMessage"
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


def test_view_runs_the_gate(session, queued, from_evolution):
    client = APIClient()
    assert client.post("/api/waweb/", upsert(session, jid(STRANGER)), format="json").status_code == 200
    assert queued == []
    assert client.post("/api/waweb/", upsert(session, jid(ALLOWED)), format="json").status_code == 200
    assert len(queued) == 1


def test_view_failure_logs_no_event_and_asks_for_a_retry(session, queued, from_evolution, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    def broken(event_data):
        raise RuntimeError(f"database down while handling {event_data}")

    monkeypatch.setattr(gate, "handle", broken)
    client = APIClient()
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


def test_view_refuses_a_logged_in_user_who_is_not_evolution(session, queued, user, monkeypatch):
    import socket

    monkeypatch.setattr(socket, "gethostbyname", lambda name: "10.9.9.9")
    client = APIClient()
    client.force_authenticate(user=user)
    assert client.post("/api/waweb/", upsert(session, jid(ALLOWED)), format="json").status_code in (401, 403)
    assert queued == []


def test_view_takes_json_only(session, queued, from_evolution):
    client = APIClient()
    response = client.post("/api/waweb/", {"event": "messages.upsert", "file": SECRET_TEXT}, format="multipart")
    assert response.status_code == 400
    response = client.post("/api/waweb/", "not json", content_type="application/json")
    assert response.status_code == 400
    assert queued == []



# ------------------------------------------------- final review (Astra)


def test_lid_history_without_phone_is_counted(session, queued, fake_redis):
    batch = [
        history_message("123456789012345@lid", msg_id="L1"),
        history_message("123456789012346@lid", msg_id="L2", addressingMode="lid"),
        history_message("123456789012347@lid", msg_id="L3", remoteJidAlt=jid(ALLOWED)),  # resolved
        history_message(jid(STRANGER), msg_id="S1"),
    ]
    gate.handle(history_event(session, batch))
    day = next(iter(fake_redis.data)).split(":")[3]
    values = gate.counters(session.session, day)
    assert values["history:lid_unresolved"] == 2
    assert values["history:denied"] == 3
    for key in fake_redis.data:
        assert "123456789012345" not in key


def test_gate_stats_command_shows_the_lid_counter(session, fake_redis):
    from io import StringIO

    from django.core.management import call_command

    gate.handle(history_event(session, [history_message("123456789012345@lid")]))
    out = StringIO()
    call_command("waweb_gate_stats", "--days", "1", stdout=out)
    assert "history:lid_unresolved=1" in out.getvalue()
    assert "123456789012345" not in out.getvalue()
