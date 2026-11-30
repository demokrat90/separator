import base64
import re
import logging
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from django.conf import settings as django_settings
from django.utils import timezone

from separator.waweb import tasks
from separator.waweb.models import HistoryComment, Server, Session

from .conftest import ALLOWED, OWN, SECRET_TEXT, jid, upsert

STRANGER_2 = "15550100009"

pytestmark = pytest.mark.django_db


class FakeResponse:
    def __init__(self, status_code=200, payload=None, raw=None):
        self.status_code = status_code
        self._payload = payload or {}
        self._raw = raw
        self.text = "body withheld"
        self.closed = False

    def json(self):
        return self._payload

    def iter_content(self, chunk_size=1):
        import json as _json

        body = self._raw if self._raw is not None else _json.dumps(self._payload).encode()
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]

    def close(self):
        self.closed = True


@pytest.fixture()
def evolution(monkeypatch):
    """Fake Evolution HTTP API (requests.post from separator.waweb.tasks)."""
    calls = []
    answers = {}

    def post(url, json=None, headers=None, **kwargs):
        calls.append({"url": url, "json": json, "kwargs": kwargs})
        for suffix, answer in answers.items():
            if suffix in url:
                if isinstance(answer, Exception):
                    raise answer
                if callable(answer) and not isinstance(answer, FakeResponse):
                    return answer()
                return answer
        return FakeResponse(404)

    monkeypatch.setattr(tasks.requests, "post", post)
    return {"calls": calls, "answers": answers}


@pytest.fixture()
def to_bitrix(monkeypatch):
    sent = []
    temp_files = []
    from separator.bitrix import tasks as bitrix_tasks
    from separator.bitrix import utils as bitrix_utils

    monkeypatch.setattr(bitrix_tasks.send_messages, "delay", lambda *a, **kw: sent.append((a, kw)))

    def save_temp_file(content, name, app_instance):
        temp_files.append((content, name))
        return f"https://separator.example.test/temp/{name}"

    monkeypatch.setattr(bitrix_utils, "save_temp_file", save_temp_file)
    return {"sent": sent, "files": temp_files}


@pytest.fixture()
def alerts_sent(monkeypatch):
    from separator.waq import alerts

    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda text: sent.append(("alert-chat", text)) or True)
    monkeypatch.setattr(alerts, "send_to_chat", lambda text, chat_id=None, **kw: sent.append((chat_id, text)) or True)
    return sent


def passed(event, queued):
    """The event as the gate queues it (with the checked data["_peer"])."""
    from separator.waweb import gate

    assert gate.handle(event) == gate.QUEUED
    return queued[-1]["args"][0]


def media_event(session, msg_type, body, inline=None):
    event = upsert(session, jid(ALLOWED))
    event["data"]["messageType"] = msg_type
    event["data"]["message"] = {msg_type: body}
    if inline is not None:
        event["data"]["message"]["base64"] = inline
    return event


# ------------------------------------------------------------------ messages


def test_incoming_text_goes_to_the_open_line(session, evolution, to_bitrix, queued):
    tasks.event_processor(passed(upsert(session, jid(ALLOWED)), queued))
    (args, kwargs), = to_bitrix["sent"]
    assert args[1] == ALLOWED
    assert args[2] == SECRET_TEXT
    assert [call["url"].rsplit("/", 2)[-2] for call in evolution["calls"]] == ["fetchProfilePictureUrl"]


def test_media_from_the_event_needs_no_evolution_download(session, evolution, to_bitrix, queued):
    content = b"%PDF-1.4 test"
    event = media_event(
        session,
        "documentMessage",
        {"fileName": "brochure.pdf", "mimetype": "application/pdf", "caption": "Brochure"},
        inline=base64.b64encode(content).decode(),
    )
    tasks.event_processor(passed(event, queued))
    assert not any("getBase64FromMediaMessage" in call["url"] for call in evolution["calls"])
    (stored, name), = to_bitrix["files"]
    assert stored == content
    assert re.fullmatch(r"waweb-[0-9a-f]{32}\.pdf", name)  # unique storage name
    (args, kwargs), = to_bitrix["sent"]
    assert kwargs["attachments"][0]["name"] == "brochure.pdf"  # the original name is only shown


def test_media_name_without_file_name(session, evolution, to_bitrix, queued):
    event = media_event(session, "imageMessage", {"mimetype": "image/jpeg"}, inline=base64.b64encode(b"jpg").decode())
    tasks.event_processor(passed(event, queued))
    assert to_bitrix["files"][0][1].endswith(".jpg")
    (args, kwargs), = to_bitrix["sent"]
    assert kwargs["attachments"][0]["name"] == "3EB0TESTMSG1.jpg"


def test_media_fallback_sends_the_whole_message(session, evolution, to_bitrix, queued):
    evolution["answers"]["getBase64FromMediaMessage"] = FakeResponse(
        201, {"base64": base64.b64encode(b"voice").decode(), "fileName": "3EB0TESTMSG1.oga"}
    )
    event = media_event(session, "audioMessage", {"mimetype": "audio/ogg; codecs=opus", "ptt": True, "mediaKey": "k"})
    tasks.event_processor(passed(event, queued))
    call = next(c for c in evolution["calls"] if "getBase64FromMediaMessage" in c["url"])
    # Evolution keeps no messages: it gets the key AND the content to download from.
    assert call["json"] == {
        "message": {
            "key": event["data"]["key"],
            "message": {"audioMessage": {"mimetype": "audio/ogg; codecs=opus", "ptt": True, "mediaKey": "k"}},
        }
    }
    assert to_bitrix["files"][0][0] == b"voice"
    assert to_bitrix["sent"][0][1]["attachments"][0]["name"] == "3EB0TESTMSG1.oga"


def test_failure_carries_no_event_data(session, evolution, monkeypatch, caplog, queued):
    caplog.set_level(logging.DEBUG)
    from separator.bitrix import tasks as bitrix_tasks

    def broken(*args, **kwargs):
        raise RuntimeError(f"broker down {args}")

    monkeypatch.setattr(bitrix_tasks.send_messages, "delay", broken)
    with pytest.raises(tasks.WawebEventError) as error:
        tasks.event_processor(passed(upsert(session, jid(ALLOWED)), queued))
    assert SECRET_TEXT not in str(error.value)
    assert ALLOWED not in str(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__
    assert SECRET_TEXT not in caplog.text
    assert ALLOWED not in caplog.text


def test_unknown_message_type_does_not_crash(session, evolution, to_bitrix, queued):
    event = upsert(session, jid(ALLOWED))
    event["data"]["messageType"] = "stickerMessage"
    event["data"]["message"] = {"stickerMessage": {}}
    assert tasks.event_processor(passed(event, queued)) == "nothing to send"
    assert to_bitrix["sent"] == []


def test_tasks_keep_no_results():
    for task in (tasks.event_processor, tasks.store_history, tasks.sync_history, tasks.run_schedule, tasks.refresh_allowed):
        assert task.ignore_result is True
        assert task.queue == "waweb"


def test_worker_takes_the_gate_number_only(session, evolution, to_bitrix):
    # Without the checked number nothing is fetched or delivered.
    event = upsert(session, "123456789012345@lid", remoteJidAlt=jid(ALLOWED), addressingMode="lid")
    assert tasks.event_processor(event) == "no checked peer"
    group = upsert(session, "120363000000000000@g.us", remoteJidAlt=jid(ALLOWED))
    group["data"]["_peer"] = None
    assert tasks.event_processor(group) == "no checked peer"
    assert evolution["calls"] == [] and to_bitrix["sent"] == []


def test_worker_delivers_to_the_checked_number(session, evolution, to_bitrix, queued):
    # A LID chat: the gate's number (from remoteJidAlt), not the LID digits.
    event = upsert(session, "123456789012345@lid", remoteJidAlt=jid(ALLOWED))
    tasks.event_processor(passed(event, queued))
    (args, kwargs), = to_bitrix["sent"]
    assert args[1] == ALLOWED


def test_worker_checks_mode_and_list_again(session, evolution, to_bitrix, queued):
    from .conftest import list_changed

    event = passed(upsert(session, jid(ALLOWED)), queued)
    Session.objects.filter(pk=session.pk).update(filter_mode=Session.FILTER_DRY_RUN)
    assert tasks.event_processor(event) == "filter not on"
    Session.objects.filter(pk=session.pk).update(filter_mode=Session.FILTER_ON)
    from separator.waweb.models import AllowedPhone

    AllowedPhone.objects.filter(session=session, phone=ALLOWED).delete()
    list_changed(session)
    assert tasks.event_processor(event) == "no longer allowed"
    # nothing fetched (avatar, media) and nothing delivered
    assert evolution["calls"] == [] and to_bitrix["sent"] == []


def test_event_apikey_is_never_taken_over(session, evolution, to_bitrix, queued):
    session.apikey = "admin-key"
    session.save()
    event = upsert(session, jid(ALLOWED))
    event["apikey"] = "from-the-event"
    tasks.event_processor(event | {"data": dict(event["data"], _peer=ALLOWED)})
    session.refresh_from_db()
    assert session.apikey == "admin-key"


def test_store_history_retries_database_hiccups():
    from django.db import InterfaceError, OperationalError

    assert set(tasks.store_history.autoretry_for) == {OperationalError, InterfaceError}
    assert tasks.store_history.retry_backoff
    assert tasks.store_history.max_retries >= 5


def test_store_history_is_idempotent(session, queued):
    from separator.waweb.models import HistoryMessage

    batch = [{"id": "H1", "phone": ALLOWED, "from_me": False, "ts": 1764496800, "text": "x"}]
    assert tasks.store_history(session.pk, batch) == 1
    assert tasks.store_history(session.pk, batch) == 0  # a retry of the same batch
    assert HistoryMessage.objects.count() == 1


# -------------------------------------------------------------- connection


def connection(session, state, **extra):
    return {"event": "connection.update", "instance": str(session.session), "data": {"state": state, **extra}}


def test_unlinked_phone_alerts_once(session, alerts_sent):
    tasks.event_processor(connection(session, "connecting"))
    assert alerts_sent == []  # a normal reconnect
    tasks.event_processor(connection(session, "close", statusReason=401))
    tasks.event_processor(connection(session, "close", statusReason=401))
    assert alerts_sent == [("alert-chat", tasks.DISCONNECT_ALERT)]
    session.refresh_from_db()
    assert session.status == "close" and session.disconnect_alerted
    tasks.event_processor(connection(session, "open", wuid=jid(OWN)))
    session.refresh_from_db()
    assert not session.disconnect_alerted
    session.alert_chat_id = "-100555"
    session.save()
    tasks.event_processor(connection(session, "refused"))
    assert alerts_sent[-1] == ("-100555", tasks.DISCONNECT_ALERT)


def test_never_linked_session_does_not_alert(server, alerts_sent):
    session = Session.objects.create(server=server, status="connecting")
    tasks.event_processor(connection(session, "refused"))
    assert alerts_sent == []


def test_alert_has_no_customer_data():
    assert not any(ch.isdigit() for ch in tasks.DISCONNECT_ALERT)


def test_stale_connection_alerts_once(session, alerts_sent):
    session.status = "connecting"
    session.status_changed_at = timezone.now() - timedelta(seconds=tasks.STALE_SECONDS + 60)
    session.save()
    assert tasks.check_stale_connections() == 1
    assert tasks.check_stale_connections() == 0
    assert len(alerts_sent) == 1


def test_open_session_is_not_stale(session, alerts_sent):
    session.status_changed_at = timezone.now() - timedelta(days=3)
    session.save()
    assert tasks.check_stale_connections() == 0


def test_linking_does_not_create_a_vendor_lead(session, monkeypatch, user):
    from separator.bitrix import tasks as bitrix_tasks

    def no_lead(*args, **kwargs):
        raise AssertionError("prepare_lead must not run")

    monkeypatch.setattr(bitrix_tasks.prepare_lead, "delay", no_lead)
    user.integrator = False
    user.save()
    session.owner = user
    session.phone = None
    session.save()
    tasks.event_processor(connection(session, "open", wuid=jid(OWN)))
    session.refresh_from_db()
    assert session.phone == OWN
    assert session.owner_id == user.id


# --------------------------------------------------------------- schedule


def test_store_history_queues_a_redacted_sync(session, queued):
    tasks.store_history(session.pk, [{"id": "H1", "phone": ALLOWED, "from_me": False, "ts": 1764496800, "text": "x"}])
    call, = queued
    assert call["task"] == "sync_history"
    assert call["options"]["argsrepr"] == "(redacted)"
    assert call["options"]["countdown"] > 120


def test_run_schedule_writes_history_kept_in_dry_run_after_the_switch(session, monkeypatch):
    from separator.waweb import history, whitelist

    from .test_history import FakeBitrix, item

    bitrix = FakeBitrix()
    monkeypatch.setattr(whitelist, "refresh", lambda s: None)
    monkeypatch.setattr(whitelist, "alert_if_stale", lambda s: False)
    real_sync = history.sync
    monkeypatch.setattr(history, "sync", lambda pk: real_sync(pk, call_method=bitrix))
    session.filter_mode = Session.FILTER_DRY_RUN
    session.save()
    tasks.store_history(session.pk, [item()])
    history.mark_batch(session.pk, now=timezone.now() - timedelta(seconds=history.PAUSE_SECONDS + 5))
    tasks.run_schedule()
    assert bitrix.calls == []
    session.filter_mode = Session.FILTER_ON
    session.save()  # the list is invalidated by the switch ...
    tasks.run_schedule()
    assert bitrix.calls == []
    whitelist.publish(session, {ALLOWED: (501, 9001)})  # ... until a refresh after it
    tasks.run_schedule()
    assert "crm.timeline.comment.add" in bitrix.calls
    assert HistoryComment.objects.get(session=session).comment_id


def test_run_schedule(session, server, monkeypatch):
    from separator.waweb import history, whitelist

    refreshed, synced = [], []
    monkeypatch.setattr(whitelist, "refresh", lambda s: refreshed.append(s.pk))
    monkeypatch.setattr(whitelist, "alert_if_stale", lambda s: False)
    monkeypatch.setattr(history, "sync", lambda pk: synced.append(pk))
    dry = Session.objects.create(server=server, filter_mode=Session.FILTER_DRY_RUN, allowed_responsible_ids="31")
    Session.objects.create(server=server, filter_mode=Session.FILTER_OFF)
    tasks.run_schedule()
    assert sorted(refreshed) == sorted([session.pk, dry.pk])
    assert synced == [session.pk]


def test_beat_runs_the_schedule_on_the_waweb_queue(settings):
    entry = settings.CELERY_BEAT_SCHEDULE["waweb-run-schedule"]
    assert entry["task"] == "separator.waweb.tasks.run_schedule"
    assert entry["schedule"] == 300.0
    assert entry["options"]["queue"] == "waweb"
    assert settings.WAWEB_VENDOR_LEAD is False


# --------------------------------------------------------- deployment files


def load(name):
    return yaml.safe_load(Path(django_settings.BASE_DIR, name).read_text())


def test_evolution_compose_override():
    evolution = load("docker-compose.photon-evolution.yml")["services"]["evolution"]
    image = evolution["image"]
    assert image.startswith("evoapicloud/evolution-api:v2.3.8@sha256:")
    assert "latest" not in image
    assert "ports" not in evolution and "expose" not in evolution
    assert evolution["networks"] == ["separator"]
    assert evolution["restart"] == "unless-stopped"
    assert evolution["mem_limit"] == "768m"
    assert evolution["logging"] == {"driver": "none"}
    assert "env_file" not in evolution  # the Separator .env stays out of it
    env = evolution["environment"]
    assert env["AUTHENTICATION_API_KEY"].startswith("${EVOLUTION_API_KEY:?")
    for name in (
        "DATABASE_SAVE_DATA_NEW_MESSAGE",
        "DATABASE_SAVE_MESSAGE_UPDATE",
        "DATABASE_SAVE_DATA_CONTACTS",
        "DATABASE_SAVE_DATA_CHATS",
        "DATABASE_SAVE_DATA_LABELS",
        "DATABASE_SAVE_DATA_HISTORIC",
        "DATABASE_SAVE_IS_ON_WHATSAPP",
        "TELEMETRY_ENABLED",
        "CACHE_REDIS_ENABLED",
        "WEBSOCKET_ENABLED",
        "AUTHENTICATION_EXPOSE_IN_FETCH_INSTANCES",
    ):
        assert env[name] == "false", name
    assert env["DATABASE_SAVE_DATA_INSTANCE"] == "true"
    assert "/evolution?" in env["DATABASE_CONNECTION_URI"]
    assert env["CONFIG_SESSION_PHONE_CLIENT"] == "Photon CRM"
    assert env["LOG_LEVEL"] == "ERROR"
    assert env["WEBHOOK_GLOBAL_ENABLED"] == "true"
    assert env["WEBHOOK_GLOBAL_URL"] == "http://separator-web:8000/api/waweb/"
    events_on = sorted(k for k, v in env.items() if k.startswith("WEBHOOK_EVENTS_") and v == "true")
    assert events_on == [
        "WEBHOOK_EVENTS_CONNECTION_UPDATE",
        "WEBHOOK_EVENTS_MESSAGES_SET",
        "WEBHOOK_EVENTS_MESSAGES_UPSERT",
        "WEBHOOK_EVENTS_SEND_MESSAGE",
    ]


def test_waweb_has_its_own_worker():
    main = load("docker-compose.photon.yml")["services"]
    override = load("docker-compose.photon-evolution.yml")["services"]
    worker = override["worker-waweb"]
    misc = main["worker-misc"]
    assert worker["environment"]["CELERY_QUEUE"] == "waweb"
    assert worker["environment"]["CELERY_CONCURRENCY"] == "1"
    assert worker["mem_limit"] == "300m"
    assert worker["container_name"] == "separator-worker-waweb"
    # the same as worker-misc otherwise
    same = {k: v for k, v in misc["environment"].items() if k != "CELERY_QUEUE"}
    assert {k: v for k, v in worker["environment"].items() if k != "CELERY_QUEUE"} == same
    for key in ("build", "image", "command", "env_file", "volumes", "networks", "depends_on", "restart", "extra_hosts"):
        assert worker[key] == misc[key], key
    # waweb leaves worker-misc in the override only
    queues = override["worker-misc"]["environment"]["CELERY_QUEUE"].split(",")
    assert "waweb" not in queues
    assert set(queues) == set(misc["environment"]["CELERY_QUEUE"].split(",")) - {"waweb"}
    assert set(override["worker-misc"]) == {"environment"}


def test_override_matches_the_main_compose():
    main = load("docker-compose.photon.yml")
    assert main["networks"]["separator"]["name"] == "separator-net"
    assert main["services"]["web"]["container_name"] == "separator-web"
    assert main["services"]["db"]["container_name"] == "separator-postgres"
    assert "waweb" in main["services"]["worker-misc"]["environment"]["CELERY_QUEUE"].split(",")
    start = Path(django_settings.BASE_DIR, "compose/production/django/start").read_text()
    assert "--bind 0.0.0.0:8000" in start


def test_setup_evolution_never_writes_a_default_key(server, monkeypatch):
    from django.core.management import call_command

    for name in ("EVOLUTION_API_KEY", "AUTHENTICATION_API_KEY", "EVOLUTION_SERVER_URL", "SERVER_URL"):
        monkeypatch.delenv(name, raising=False)
    call_command("setup_evolution")
    assert Server.objects.get(pk=server.pk).api_key == "test-key"
    monkeypatch.setenv("EVOLUTION_API_KEY", "key-from-env")
    call_command("setup_evolution")
    assert Server.objects.get(pk=server.pk).api_key == "key-from-env"



# ------------------------------------------------- review round 2


def test_off_after_on_delivers_nothing(session, evolution, to_bitrix, queued):
    event = passed(upsert(session, jid(ALLOWED)), queued)
    Session.objects.filter(pk=session.pk).update(filter_mode=Session.FILTER_OFF)
    assert tasks.event_processor(event) == "filter not on"
    assert evolution["calls"] == [] and to_bitrix["sent"] == [] and to_bitrix["files"] == []


def test_revocation_during_the_media_download_stops_delivery(session, evolution, to_bitrix, queued, monkeypatch):
    from separator.waweb.models import AllowedPhone

    from .conftest import list_changed

    event = passed(media_event(session, "imageMessage", {"mimetype": "image/jpeg"}), queued)

    def slow_download(*args, **kwargs):
        AllowedPhone.objects.filter(session=session, phone=ALLOWED).delete()
        list_changed(session)
        return base64.b64encode(b"jpg").decode(), "x.jpg"

    monkeypatch.setattr(tasks, "_download_media", slow_download)
    assert tasks.event_processor(event) == "no longer allowed"
    assert to_bitrix["files"] == [] and to_bitrix["sent"] == []


def test_mode_switch_during_the_media_download_stops_delivery(session, evolution, to_bitrix, queued, monkeypatch):
    event = passed(media_event(session, "imageMessage", {"mimetype": "image/jpeg"}), queued)

    def slow_download(*args, **kwargs):
        Session.objects.filter(pk=session.pk).update(filter_mode=Session.FILTER_DRY_RUN)
        return base64.b64encode(b"jpg").decode(), "x.jpg"

    monkeypatch.setattr(tasks, "_download_media", slow_download)
    assert tasks.event_processor(event) == "filter not on"
    assert to_bitrix["files"] == [] and to_bitrix["sent"] == []



# ------------------------------------------------- final review (Astra)


GROUP = "120363000000000000@g.us"
GROUP_SECRET = "Text from the excluded group 9931"


def quoted_context():
    return {
        "stanzaId": "3EB0GROUPMSG",
        "participant": jid(STRANGER_2),
        "remoteJid": GROUP,
        "quotedMessage": {"conversation": GROUP_SECRET, "imageMessage": {"caption": GROUP_SECRET}},
    }


def test_reply_privately_quote_never_reaches_the_queue(session, queued):
    """WhatsApp "reply privately": a one-to-one message to an allowed number
    quoting a message of a group. The queued task carries neither the quoted
    text nor the group JID."""
    from separator.waweb import gate

    event = upsert(session, jid(ALLOWED), text="My private answer")
    event["data"]["contextInfo"] = quoted_context()
    event["data"]["message"]["messageContextInfo"] = {"deviceListMetadata": {"x": GROUP}}
    event["data"]["message"]["extendedTextMessage"] = {"text": "x", "contextInfo": quoted_context()}
    assert gate.handle(event) == gate.QUEUED
    task = queued[-1]["args"][0]
    assert GROUP_SECRET not in repr(task)
    assert GROUP not in repr(task)
    assert STRANGER_2 not in repr(task)
    assert task == {
        "event": "messages.upsert",
        "instance": str(session.session),
        "data": {
            "_peer": ALLOWED,
            "key": {"remoteJid": jid(ALLOWED), "fromMe": False, "id": "3EB0TESTMSG1"},
            "messageType": "conversation",
            "message": {"conversation": "My private answer"},
            "pushName": "Test Name",
            "messageTimestamp": 1764496800,
            "source": "android",
        },
    }


def test_media_keeps_only_the_download_fields(session, queued):
    from separator.waweb import gate

    event = media_event(
        session,
        "imageMessage",
        {
            "url": "https://mmg.example.test/x",
            "directPath": "/v/x",
            "mediaKey": {"0": 1, "1": 2},
            "mimetype": "image/jpeg",
            "fileLength": {"low": 2048, "high": 0, "unsigned": True},
            "caption": "Plan",
            "jpegThumbnail": {"0": 9},
            "contextInfo": quoted_context(),
        },
    )
    assert gate.handle(event) == gate.QUEUED
    image = queued[-1]["args"][0]["data"]["message"]["imageMessage"]
    assert set(image) == {"url", "directPath", "mediaKey", "mimetype", "fileLength", "caption"}
    assert GROUP_SECRET not in repr(queued[-1])


def test_history_items_carry_no_quote(session, queued):
    from separator.waweb import gate

    from .conftest import history_event, history_message

    raw = history_message(jid(ALLOWED), text="Own text")
    raw["contextInfo"] = quoted_context()
    raw["message"]["extendedTextMessage"] = {"text": "Own text", "contextInfo": quoted_context()}
    gate.handle(history_event(session, [raw]))
    assert GROUP_SECRET not in repr(queued[-1]) and GROUP not in repr(queued[-1])


def test_two_attachments_with_one_name_never_share_a_file(session, evolution, to_bitrix, queued):
    for content in (b"first passport", b"second passport"):
        event = media_event(
            session,
            "documentMessage",
            {"fileName": "../../passport.pdf", "mimetype": "application/pdf"},
            inline=base64.b64encode(content).decode(),
        )
        tasks.event_processor(passed(event, queued))
    (first, first_name), (second, second_name) = to_bitrix["files"]
    assert first_name != second_name
    assert "/" not in first_name and ".." not in first_name
    assert [call[1]["attachments"][0]["name"] for call in to_bitrix["sent"]] == ["passport.pdf", "passport.pdf"]


@pytest.mark.parametrize(
    "length",
    [26 * 1024 * 1024, str(26 * 1024 * 1024), {"low": 26 * 1024 * 1024, "high": 0, "unsigned": True}],
)
def test_large_attachment_is_not_downloaded(session, evolution, to_bitrix, queued, length):
    event = media_event(session, "videoMessage", {"mimetype": "video/mp4", "fileLength": length, "caption": "Tour"})
    tasks.event_processor(passed(event, queued))
    assert not any("getBase64FromMediaMessage" in call["url"] for call in evolution["calls"])
    assert to_bitrix["files"] == []
    (args, kwargs), = to_bitrix["sent"]
    assert args[2] == "Tour\n[вложение 26 МБ — не загружено, смотрите в WhatsApp]"


def test_download_is_cut_off_past_the_limit(session, evolution, to_bitrix, queued, settings):
    settings.WAWEB_MAX_MEDIA_BYTES = 1000
    answer = FakeResponse(201, raw=b'{"base64": "' + b"A" * 5000 + b'"}')
    evolution["answers"]["getBase64FromMediaMessage"] = answer
    event = media_event(session, "imageMessage", {"mimetype": "image/jpeg"})  # no fileLength given
    tasks.event_processor(passed(event, queued))
    assert answer.closed
    call = next(c for c in evolution["calls"] if "getBase64FromMediaMessage" in c["url"])
    assert call["kwargs"]["stream"] is True and call["kwargs"]["timeout"]
    assert to_bitrix["files"] == []
    assert "не загружено, смотрите в WhatsApp" in to_bitrix["sent"][0][0][2]


def test_failed_download_sends_a_note_after_retries(session, evolution, to_bitrix, queued, no_sleep):
    import requests

    evolution["answers"]["getBase64FromMediaMessage"] = requests.ConnectionError("evolution down")
    event = media_event(session, "audioMessage", {"mimetype": "audio/ogg", "ptt": True})
    tasks.event_processor(passed(event, queued))
    downloads = [c for c in evolution["calls"] if "getBase64FromMediaMessage" in c["url"]]
    assert len(downloads) == tasks.MEDIA_ATTEMPTS == 3
    assert no_sleep == [2, 5]
    (args, kwargs), = to_bitrix["sent"]
    assert args[2] == "[голосовое не загрузилось]"


@pytest.mark.parametrize(
    "msg_type, body, note",
    [
        ("imageMessage", {}, "[фото не загрузилось]"),
        ("documentMessage", {"caption": "Contract"}, "Contract\n[документ не загрузился]"),
        ("videoMessage", {}, "[видео не загрузилось]"),
    ],
)
def test_failed_download_notes(session, evolution, to_bitrix, queued, msg_type, body, note):
    event = media_event(session, msg_type, dict(body, mimetype="application/octet-stream"))
    tasks.event_processor(passed(event, queued))
    assert to_bitrix["sent"][0][0][2] == note


def test_avatar_failure_does_not_lose_the_message(session, evolution, to_bitrix, queued):
    import requests

    evolution["answers"]["fetchProfilePictureUrl"] = requests.Timeout("slow")
    tasks.event_processor(passed(upsert(session, jid(ALLOWED)), queued))
    (args, kwargs), = to_bitrix["sent"]
    assert args[2] == SECRET_TEXT and kwargs["profilepic_url"] is None
    avatar = next(c for c in evolution["calls"] if "fetchProfilePictureUrl" in c["url"])
    assert avatar["kwargs"]["timeout"] == 5


def test_every_evolution_call_has_a_timeout():
    import ast
    import inspect

    from separator.waweb import views

    for module in (tasks, views):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("get", "post", "delete")
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "requests"
            ):
                assert any(kw.arg == "timeout" for kw in node.keywords), (module.__name__, node.lineno)


# connection state (GET /instance/connectionState/{instance})


@pytest.fixture()
def state_api(monkeypatch):
    calls = []
    answers = []

    def get(url, headers=None, **kwargs):
        calls.append({"url": url, "kwargs": kwargs})
        answer = answers.pop(0) if answers else FakeResponse(200, {"instance": {"state": "open"}})
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(tasks.requests, "get", get)
    return {"calls": calls, "answers": answers}


def test_open_session_reported_open_stays_quiet(session, state_api, alerts_sent):
    assert tasks.check_connection_states() == 0
    call, = state_api["calls"]
    assert call["url"] == f"http://evolution:8080/instance/connectionState/{session.session}"
    assert call["kwargs"]["timeout"] == 5
    assert alerts_sent == []


@pytest.mark.parametrize("answer, status", [
    (FakeResponse(200, {"instance": {"instanceName": "x", "state": "close"}}), "close"),
    (FakeResponse(200, {"instance": {"state": "connecting"}}), "connecting"),
    (FakeResponse(404), "close"),
])
def test_confirmed_non_open_alerts_once(session, state_api, alerts_sent, answer, status):
    state_api["answers"].append(answer)
    assert tasks.check_connection_states() == 1
    session.refresh_from_db()
    assert session.status == status and session.disconnect_alerted
    state_api["answers"].append(answer)
    assert tasks.check_connection_states() == 0  # the same episode: no second alert
    assert alerts_sent == [("alert-chat", tasks.DISCONNECT_ALERT)]


def test_three_failed_checks_in_a_row_alert(session, state_api, alerts_sent):
    import requests

    state_api["answers"].extend([requests.ConnectionError("down"), FakeResponse(500), requests.Timeout("slow")])
    assert tasks.check_connection_states() == 0
    assert tasks.check_connection_states() == 0
    assert tasks.check_connection_states() == 1
    assert len(alerts_sent) == 1
    session.refresh_from_db()
    assert session.status == "open"  # unknown, not changed


def test_a_good_check_resets_the_failures(session, state_api, alerts_sent):
    import requests

    state_api["answers"].extend([requests.ConnectionError("down"), requests.ConnectionError("down")])
    tasks.check_connection_states()
    tasks.check_connection_states()
    tasks.check_connection_states()  # open
    state_api["answers"].extend([requests.ConnectionError("down"), requests.ConnectionError("down")])
    tasks.check_connection_states()
    tasks.check_connection_states()
    assert alerts_sent == []



# ------------------------------------------------- verification round


def test_state_poll_ends_the_episode_without_a_webhook(session, state_api, alerts_sent):
    state_api["answers"].append(FakeResponse(200, {"instance": {"state": "close"}}))
    assert tasks.check_connection_states() == 1
    session.refresh_from_db()
    assert session.status == "close" and session.disconnect_alerted
    # back to open, seen by the poll only (no "open" webhook)
    state_api["answers"].append(FakeResponse(200, {"instance": {"state": "open"}}))
    assert tasks.check_connection_states() == 0
    session.refresh_from_db()
    assert session.status == "open" and not session.disconnect_alerted
    # dropped again: a second alert
    state_api["answers"].append(FakeResponse(200, {"instance": {"state": "close"}}))
    assert tasks.check_connection_states() == 1
    assert len(alerts_sent) == 2


def test_state_poll_open_resets_the_failure_count(session, state_api, alerts_sent):
    import requests

    Session.objects.filter(pk=session.pk).update(status="connecting")
    state_api["answers"].extend([requests.ConnectionError("down"), requests.ConnectionError("down")])
    tasks.check_connection_states()
    tasks.check_connection_states()
    tasks.check_connection_states()  # open
    session.refresh_from_db()
    assert session.status == "open"
    state_api["answers"].extend([requests.ConnectionError("down"), requests.ConnectionError("down")])
    tasks.check_connection_states()
    tasks.check_connection_states()
    assert alerts_sent == []


@pytest.mark.parametrize("size, padding", [(1000, "=="), (999, ""), (998, "=")])
def test_b64_size_counts_the_padding_out(size, padding):
    encoded = base64.b64encode(b"x" * size).decode()
    assert encoded.endswith(padding) and (padding or not encoded.endswith("="))
    assert tasks.b64_size(encoded) == size


@pytest.mark.parametrize("size, kept", [(1000, True), (1001, False)])
def test_file_exactly_at_the_limit_passes(session, evolution, to_bitrix, queued, settings, size, kept):
    settings.WAWEB_MAX_MEDIA_BYTES = 1000
    content = b"x" * size
    # downloaded through Evolution (no fileLength announced)
    evolution["answers"]["getBase64FromMediaMessage"] = FakeResponse(
        201, {"base64": base64.b64encode(content).decode(), "fileName": "a.bin"}
    )
    tasks.event_processor(passed(media_event(session, "documentMessage", {"mimetype": "application/pdf"}), queued))
    # inline in the event
    tasks.event_processor(
        passed(
            media_event(
                session, "documentMessage", {"mimetype": "application/pdf"}, inline=base64.b64encode(content).decode()
            ),
            queued,
        )
    )
    if kept:
        assert [stored for stored, _name in to_bitrix["files"]] == [content, content]
    else:
        assert to_bitrix["files"] == []
        assert all("не загружено, смотрите в WhatsApp" in call[0][2] for call in to_bitrix["sent"])
