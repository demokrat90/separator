"""Shared fixtures of the waweb tests. All numbers are fictional (NANP 555-01xx
is reserved for fiction); no network call can leave a test."""

import pytest

from separator.bitrix.models import AppInstance, Bitrix, Connector, Credential, Line, User
from separator.waweb.models import AllowedPhone, Server, Session

OWN = "15550100000"
ALLOWED = "15550100001"
STRANGER = "15550100002"
ALLOWED_2 = "15550100003"
SECRET_TEXT = "Personal secret text 4711"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import requests

    def blocked(*args, **kwargs):
        raise RuntimeError("network is blocked in waweb tests")

    monkeypatch.setattr(requests.sessions.Session, "request", blocked)


@pytest.fixture(autouse=True)
def clean_cache():
    from django.core.cache import cache

    from separator.waweb import whitelist

    cache.clear()
    whitelist.clear_cache()
    yield
    cache.clear()
    whitelist.clear_cache()


def list_changed(session):
    """After a test edits AllowedPhone rows by hand: what publish() does to the
    readers (a new version, the in-memory copies dropped)."""
    from separator.waweb import whitelist

    Session.objects.filter(pk=session.pk).update(allowed_version=session.allowed_version + 1)
    session.allowed_version += 1
    whitelist.clear_cache()


class FakePipeline:
    def __init__(self, store):
        self.store = store
        self.ops = []

    def incrby(self, key, amount):
        self.ops.append(("incrby", key, amount))
        return self

    def expire(self, key, seconds):
        self.ops.append(("expire", key, seconds))
        return self

    def execute(self):
        for op, key, value in self.ops:
            if op == "incrby":
                self.store.data[key] = self.store.data.get(key, 0) + value
            else:
                self.store.ttl[key] = value
        self.ops = []


class FakeRedis:
    def __init__(self):
        self.data = {}
        self.ttl = {}

    def pipeline(self):
        return FakePipeline(self)

    def get(self, key):
        value = self.data.get(key)
        return None if value is None else str(value).encode()

    def exists(self, key):
        return key in self.data

    def setex(self, key, ttl, value):
        self.data[key] = value


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """The media download back-off never really sleeps in tests."""
    from separator.waweb import tasks

    slept = []
    monkeypatch.setattr(tasks, "_sleep", slept.append)
    return slept


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    from separator.waweb import tasks, utils

    fake = FakeRedis()
    monkeypatch.setattr(utils, "redis_client", fake)
    monkeypatch.setattr(tasks, "redis_client", fake)
    return fake


@pytest.fixture(autouse=True)
def queued(monkeypatch):
    """Every publish of a waweb task is recorded here, never sent to a broker.
    .delay() must not be used on the webhook path (it would carry the event
    into the task-sent events unredacted): it fails the test."""
    from separator.waweb import tasks

    calls = []

    def recorder(name):
        def apply_async(args=None, kwargs=None, **options):
            calls.append({"task": name, "args": args, "kwargs": kwargs, "options": options})

        return apply_async

    def no_delay(*args, **kwargs):
        raise AssertionError("delay() used: arguments would not be redacted")

    for name in ("event_processor", "store_history", "sync_history", "refresh_allowed"):
        task = getattr(tasks, name)
        monkeypatch.setattr(task, "apply_async", recorder(name))
        monkeypatch.setattr(task, "delay", no_delay)
    return calls


@pytest.fixture()
def server(db):
    return Server.objects.create(url="http://evolution:8080", api_key="test-key")


@pytest.fixture()
def portal(db):
    portal = Bitrix.objects.create(domain="portal.example.test", member_id="test-member")
    app_instance = AppInstance.objects.create(portal=portal, auth_status="L")
    admin = User.objects.create(bitrix=portal, user_id=1, admin=True)
    Credential.objects.create(app_instance=app_instance, user=admin, access_token="test", refresh_token="test")
    connector = Connector.objects.create(service="waweb", code="test-waweb-connector")
    line = Line.objects.create(line_id="9", connector=connector, portal=portal)
    return {"portal": portal, "app_instance": app_instance, "line": line, "admin": admin}


@pytest.fixture()
def session(server, portal):
    from django.utils import timezone

    now = timezone.now()
    session = Session.objects.create(
        server=server,
        phone=OWN,
        status="open",
        filter_mode=Session.FILTER_ON,
        allowed_responsible_ids="31,39",
        app_instance=portal["app_instance"],
        line=portal["line"],
        allowed_refreshed_at=now,
        allowed_version=1,
    )
    AllowedPhone.objects.create(session=session, phone=ALLOWED, contact_id=501, deal_id=9001, refreshed_at=now)
    AllowedPhone.objects.create(session=session, phone=ALLOWED_2, contact_id=502, deal_id=9002, refreshed_at=now)
    return session


@pytest.fixture()
def from_evolution(monkeypatch):
    """The test client (REMOTE_ADDR 127.0.0.1) is the evolution container."""
    import socket

    monkeypatch.setattr(socket, "gethostbyname", lambda name: "127.0.0.1" if name == "evolution" else "10.9.9.9")


def jid(number, server="s.whatsapp.net"):
    return f"{number}@{server}"


def upsert(session, remote_jid, text=SECRET_TEXT, from_me=False, event="messages.upsert", **key_extra):
    """A messages.upsert / send.message webhook body as Evolution 2.3.8 sends
    it (webhook.controller.ts emit(): event, instance, data, ...)."""
    key = {"remoteJid": remote_jid, "fromMe": from_me, "id": "3EB0TESTMSG1"}
    key.update(key_extra)
    return {
        "event": event,
        "instance": str(session.session),
        "data": {
            "key": key,
            "pushName": "Test Name",
            "status": "DELIVERY_ACK",
            "message": {"conversation": text},
            "messageType": "conversation",
            "messageTimestamp": 1764496800,
            "instanceId": "test-instance-id",
            "source": "android",
        },
        "destination": "http://separator-web:8000/api/waweb/messages-upsert",
        "date_time": "2026-11-30T12:00:00.000Z",
        "sender": jid(OWN),
        "server_url": "http://evolution:8080",
        "apikey": None,
    }


def history_message(remote_jid, text=SECRET_TEXT, from_me=False, msg_id="3EB0HIST1", ts=1764496800, **key_extra):
    key = {"remoteJid": remote_jid, "fromMe": from_me, "id": msg_id}
    key.update(key_extra)
    return {
        "key": key,
        "pushName": "Test Name",
        "message": {"conversation": text},
        "messageType": "conversation",
        "messageTimestamp": ts,
        "instanceId": "test-instance-id",
        "source": "android",
    }


def history_event(session, messages):
    return {
        "event": "messages.set",
        "instance": str(session.session),
        "data": messages,
        "isLatest": False,
        "progress": 40,
        "sender": jid(OWN),
        "apikey": None,
    }
