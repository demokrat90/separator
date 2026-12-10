"""POST /api/waq/lead/: signature, validation, idempotency, blocked leads."""

import hashlib
import hmac
import json
import time

import pytest
from django.urls import reverse

from separator.waq import localtime, tasks
from separator.waq.models import WaqLead, WaqSettings

from .conftest import CUSTOMER

pytestmark = pytest.mark.django_db

SECRET = "test-waq-secret"

BODY = {
    "deal_id": 4242,
    "phone": "+1 555 010 0001",
    "wa_allowed": True,
    "created_at": "2026-10-12T10:00:00Z",
    "name": "Test Person",
    "project": "Test Project",
    "page_url": "https://example.test/listing",
    "site": "test-site",
    "lang": "en",
    "form_type": "test_form",
    "preferred_channel": "whatsapp",
    "consent": {"whatsapp": True},
}


@pytest.fixture(autouse=True)
def _secret(settings, db):
    settings.WAQ_HMAC_SECRET = SECRET
    enabled = WaqSettings.load()
    enabled.enabled = True
    enabled.save()
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()


@pytest.fixture()
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tasks.send_confirmation, "apply_async", lambda *a, **kw: calls.append((a, kw))
    )
    return calls


def sign(raw, ts=None, secret=SECRET, body_only=False, upper=False):
    ts = str(int(time.time()) if ts is None else ts)
    message = raw if body_only else ts.encode() + b"." + raw
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    if upper:
        digest = digest.upper()
    return {"x-photon-timestamp": ts, "x-photon-signature": f"sha256={digest}"}


def post(client, body=BODY, headers=None, raw=None):
    raw = raw if raw is not None else json.dumps(body).encode()
    return client.post(
        reverse("waq:lead"),
        data=raw,
        content_type="application/json",
        headers=headers if headers is not None else sign(raw),
    )


def test_valid_signature_queues_the_confirmation(client, queued, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client)
    assert response.status_code == 202
    assert response.json() == {"status": "queued"}

    lead = WaqLead.objects.get(deal_id=4242)
    assert lead.phone == CUSTOMER  # normalized to E.164
    assert lead.state == WaqLead.STATE_RECEIVED
    assert lead.project == "Test Project"
    assert lead.preferred_channel == "whatsapp"
    assert lead.consent == {"whatsapp": True}
    assert lead.payload["deal_id"] == 4242
    assert lead.lead_created_at.isoformat().startswith("2026-10-12T10:00:00")
    assert queued == [((), {"args": [lead.id], "retry": False})]


def test_wrong_signature_is_rejected(client, queued):
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, secret="another-secret"))
    assert response.status_code == 401
    assert WaqLead.objects.count() == 0


def test_missing_headers_are_rejected(client, queued):
    response = post(client, headers={})
    assert response.status_code == 401


def test_old_timestamp_is_rejected(client, queued):
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, ts=int(time.time()) - 301))
    assert response.status_code == 401
    assert WaqLead.objects.count() == 0


def test_future_timestamp_is_rejected(client, queued):
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, ts=int(time.time()) + 301))
    assert response.status_code == 401


def test_signature_over_body_only_is_rejected(client, queued):
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, body_only=True))
    assert response.status_code == 401
    assert WaqLead.objects.count() == 0


def test_uppercase_hex_is_rejected(client, queued):
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, upper=True))
    assert response.status_code == 401


def test_empty_secret_rejects_everything(client, queued, settings):
    settings.WAQ_HMAC_SECRET = ""
    raw = json.dumps(BODY).encode()
    response = post(client, raw=raw, headers=sign(raw, secret=""))
    assert response.status_code == 503
    assert WaqLead.objects.count() == 0


def test_duplicate_deal_id_does_not_queue_a_second_template(
    client, queued, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        first = post(client)
    with django_capture_on_commit_callbacks(execute=True):
        second = post(client, body={**BODY, "phone": "+1 555 010 0002"})
    assert first.status_code == 202
    assert second.status_code == 202
    assert second.json() == {"status": "duplicate"}
    assert WaqLead.objects.count() == 1
    assert len(queued) == 1


def test_wa_not_allowed_is_recorded_as_blocked(client, queued, django_capture_on_commit_callbacks):
    body = {**BODY, "wa_allowed": False, "wa_reason": "prefers_email"}
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body=body)
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "prefers_email"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_BLOCKED
    assert lead.block_reason == "prefers_email"
    assert queued == []


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        json.dumps([1, 2]).encode(),
        json.dumps({**BODY, "deal_id": None}).encode(),
        json.dumps({k: v for k, v in BODY.items() if k != "phone"}).encode(),
        json.dumps({k: v for k, v in BODY.items() if k != "wa_allowed"}).encode(),
        json.dumps({k: v for k, v in BODY.items() if k != "created_at"}).encode(),
        json.dumps({**BODY, "wa_allowed": "true"}).encode(),
        json.dumps({**BODY, "phone": "not a phone"}).encode(),
        json.dumps({**BODY, "deal_id": "abc"}).encode(),
        json.dumps({**BODY, "created_at": "yesterday"}).encode(),
    ],
)
def test_bad_bodies_are_400(client, queued, raw):
    response = post(client, raw=raw, headers=sign(raw))
    assert response.status_code == 400
    assert WaqLead.objects.count() == 0


def test_unix_created_at_is_accepted(client, queued):
    response = post(client, body={**BODY, "created_at": 1791800000})
    assert response.status_code == 202
    assert int(WaqLead.objects.get().lead_created_at.timestamp()) == 1791800000


def test_get_is_not_allowed(client):
    assert client.get(reverse("waq:lead")).status_code == 405


def test_rate_limited_per_ip(client, queued):
    codes = set()
    for i in range(62):
        codes.add(post(client, body={**BODY, "deal_id": 7000 + i}).status_code)
    assert codes == {202, 429}


def test_lead_received_under_manual_stop_is_blocked_and_never_queued(
    client, queued, django_capture_on_commit_callbacks
):
    stop = WaqSettings.load()
    stop.enabled = False
    stop.save()
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client)
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "manual_stop"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "manual_stop"
    assert queued == []


# ------------------------------------------------------------------ flows (campaign_id)

CAMPAIGN = "24553754792"


def _set_enabled(value):
    cfg = WaqSettings.load()
    cfg.enabled = value
    cfg.save()


def _flow(**kwargs):
    from separator.waq.models import WaqFlow

    defaults = {"campaign_id": CAMPAIGN, "name": "Test flow", "enabled": True}
    defaults.update(kwargs)
    return WaqFlow.objects.create(**defaults)


def test_campaign_id_is_stored_and_linked_to_the_flow(client, queued, django_capture_on_commit_callbacks):
    flow = _flow()
    body = {**BODY, "campaign_id": f"  {CAMPAIGN} ", "lead_source": "site", "house_name": "H1"}
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body=body)
    assert response.status_code == 202
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.campaign_id == CAMPAIGN
    assert lead.flow == flow
    assert lead.state == WaqLead.STATE_RECEIVED
    # the other new site fields stay in the payload only
    assert lead.payload["lead_source"] == "site"
    assert lead.payload["house_name"] == "H1"
    assert queued == [((), {"args": [lead.id], "retry": False})]


def test_numeric_campaign_id_is_accepted(client, queued):
    flow = _flow()
    response = post(client, body={**BODY, "campaign_id": int(CAMPAIGN)})
    assert response.status_code == 202
    lead = WaqLead.objects.get()
    assert lead.campaign_id == CAMPAIGN
    assert lead.flow == flow


def test_lead_without_campaign_id_behaves_as_before(client, queued, django_capture_on_commit_callbacks):
    _flow()
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client)
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.campaign_id == ""
    assert lead.flow is None
    assert len(queued) == 1


def test_blank_campaign_id_is_the_same_as_none(client, queued):
    response = post(client, body={**BODY, "campaign_id": "   "})
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.campaign_id == "" and lead.flow is None


def test_unknown_campaign_id_is_blocked_and_never_queued(client, queued, django_capture_on_commit_callbacks):
    _flow(campaign_id="111")
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": "999"})
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "unknown_campaign"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_BLOCKED
    assert lead.block_reason == "unknown_campaign"
    assert lead.campaign_id == "999"
    assert lead.flow is None
    assert queued == []


def test_flow_disabled_blocks_its_lead_while_global_is_enabled(
    client, queued, django_capture_on_commit_callbacks
):
    _flow(enabled=False)
    _set_enabled(True)
    with django_capture_on_commit_callbacks(execute=True):
        flow_response = post(client, body={**BODY, "campaign_id": CAMPAIGN})
        plain_response = post(client, body={**BODY, "deal_id": 4243})
    assert flow_response.json() == {"status": "blocked", "reason": "manual_stop"}
    assert plain_response.json() == {"status": "queued"}
    flow_lead = WaqLead.objects.get(deal_id=4242)
    assert flow_lead.state == WaqLead.STATE_BLOCKED and flow_lead.flow is not None
    assert len(queued) == 1 and queued[0][1]["args"] == [WaqLead.objects.get(deal_id=4243).id]


def test_flow_enabled_passes_its_lead_while_global_is_disabled(
    client, queued, django_capture_on_commit_callbacks
):
    _flow(enabled=True)
    _set_enabled(False)
    with django_capture_on_commit_callbacks(execute=True):
        flow_response = post(client, body={**BODY, "campaign_id": CAMPAIGN})
        plain_response = post(client, body={**BODY, "deal_id": 4243})
    assert flow_response.json() == {"status": "queued"}
    assert plain_response.json() == {"status": "blocked", "reason": "manual_stop"}
    assert WaqLead.objects.get(deal_id=4242).state == WaqLead.STATE_RECEIVED
    assert WaqLead.objects.get(deal_id=4243).state == WaqLead.STATE_BLOCKED
    assert len(queued) == 1


def test_wa_not_allowed_wins_for_a_flow_lead(client, queued):
    flow = _flow()
    body = {**BODY, "campaign_id": CAMPAIGN, "wa_allowed": False, "wa_reason": "prefers_email"}
    response = post(client, body=body)
    assert response.json() == {"status": "blocked", "reason": "prefers_email"}
    assert WaqLead.objects.get().flow == flow
    assert queued == []


def test_test_phones_let_only_listed_numbers_through(client, queued, django_capture_on_commit_callbacks):
    _flow(test_phones="+15550100099\n  +1 555 010 0001  \n")
    with django_capture_on_commit_callbacks(execute=True):
        listed = post(client, body={**BODY, "campaign_id": CAMPAIGN})
        other = post(
            client, body={**BODY, "deal_id": 4243, "phone": "+1 555 010 0002", "campaign_id": CAMPAIGN}
        )
    assert listed.json() == {"status": "queued"}
    assert other.json() == {"status": "blocked", "reason": "test_only"}
    other_lead = WaqLead.objects.get(deal_id=4243)
    assert other_lead.state == WaqLead.STATE_BLOCKED and other_lead.block_reason == "test_only"
    assert len(queued) == 1


def test_empty_test_phones_lets_everyone_through(client, queued):
    # Review fix 4: only a truly empty field means "no restriction"; blanks
    # without a number now mean "to nobody" (see the test below).
    _flow(test_phones="")
    response = post(client, body={**BODY, "campaign_id": CAMPAIGN})
    assert response.json() == {"status": "queued"}


# ------------------------------------------------------- review fixes (4, 9)


@pytest.mark.parametrize("junk", ["n/a", "   ", "TBD\nnone"])
def test_flow_test_phones_without_a_single_number_block_every_lead(client, queued, junk):
    _flow(test_phones=junk)
    response = post(client, body={**BODY, "campaign_id": CAMPAIGN})
    assert response.json() == {"status": "blocked", "reason": "test_only"}
    assert queued == []


@pytest.mark.parametrize(
    "bad",
    [True, False, {"id": CAMPAIGN}, [], [CAMPAIGN], 12.5, -5, "abc", "245537-54792", "1" * 33, " 1 2 "],
)
def test_malformed_campaign_id_is_blocked_as_unknown_never_as_no_campaign(
    client, queued, django_capture_on_commit_callbacks, bad
):
    from separator.waq import flows

    _flow()
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": bad})
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "unknown_campaign"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "unknown_campaign"
    assert lead.flow is None
    # Never mistaken for a lead without a campaign (the global texts and rules).
    assert lead.campaign_id != "" and flows.is_flow_lead(lead)
    assert queued == []


def test_campaign_id_of_32_digits_is_accepted(client, queued):
    flow = _flow(campaign_id="1" * 32)
    response = post(client, body={**BODY, "campaign_id": "1" * 32})
    assert response.json() == {"status": "queued"}
    assert WaqLead.objects.get().flow == flow


@pytest.mark.parametrize("absent", ["missing", None, ""])
def test_missing_null_or_empty_campaign_id_is_no_campaign(client, queued, absent):
    body = dict(BODY)
    if absent != "missing":
        body["campaign_id"] = absent
    response = post(client, body=body)
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.campaign_id == "" and lead.flow is None


def test_overlong_campaign_id_is_never_cut_to_an_existing_flow_key(client, queued):
    _flow(campaign_id="1" * 64)
    response = post(client, body={**BODY, "campaign_id": "1" * 70})
    assert response.json() == {"status": "blocked", "reason": "unknown_campaign"}
    assert WaqLead.objects.get().flow is None
    assert queued == []


# ------------------------------------------------- flow: WhatsApp channel only


@pytest.mark.parametrize("channel", ["Email", "Telegram", "email", "phone", "Viber"])
def test_whatsapp_only_flow_blocks_another_channel_and_never_queues(
    client, queued, django_capture_on_commit_callbacks, channel
):
    flow = _flow(whatsapp_channel_only=True)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": CAMPAIGN, "preferred_channel": channel})
    assert response.status_code == 202
    assert response.json() == {"status": "blocked", "reason": "channel_not_whatsapp"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_BLOCKED
    assert lead.block_reason == "channel_not_whatsapp"
    assert lead.flow == flow
    assert lead.preferred_channel == channel
    assert queued == []


@pytest.mark.parametrize("channel", ["WhatsApp", "whatsapp", " WhatsApp ", "WHATSAPP"])
def test_whatsapp_only_flow_takes_a_whatsapp_lead(client, queued, django_capture_on_commit_callbacks, channel):
    _flow(whatsapp_channel_only=True)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": CAMPAIGN, "preferred_channel": channel})
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.state == WaqLead.STATE_RECEIVED and lead.block_reason == ""
    assert queued == [((), {"args": [lead.id], "retry": False})]


@pytest.mark.parametrize("absent", ["missing", None, "", "   "])
def test_whatsapp_only_flow_takes_a_lead_without_a_channel(
    client, queued, django_capture_on_commit_callbacks, absent
):
    _flow(whatsapp_channel_only=True)
    body = {**BODY, "campaign_id": CAMPAIGN}
    if absent == "missing":
        del body["preferred_channel"]
    else:
        body["preferred_channel"] = absent
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body=body)
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.preferred_channel is None
    assert len(queued) == 1


def test_flow_without_the_channel_flag_takes_an_email_lead_as_before(
    client, queued, django_capture_on_commit_callbacks
):
    _flow(whatsapp_channel_only=False)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": CAMPAIGN, "preferred_channel": "Email"})
    assert response.json() == {"status": "queued"}
    assert WaqLead.objects.get().state == WaqLead.STATE_RECEIVED
    assert len(queued) == 1


def test_channel_flag_is_off_by_default():
    assert _flow().whatsapp_channel_only is False


def test_lead_without_a_flow_ignores_the_channel_as_before(client, queued, django_capture_on_commit_callbacks):
    _flow(whatsapp_channel_only=True)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "preferred_channel": "Telegram"})
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get()
    assert lead.flow is None and lead.state == WaqLead.STATE_RECEIVED
    assert len(queued) == 1


def test_channel_is_checked_before_the_flow_switch(client, queued, django_capture_on_commit_callbacks):
    _flow(whatsapp_channel_only=True, enabled=False)
    with django_capture_on_commit_callbacks(execute=True):
        response = post(client, body={**BODY, "campaign_id": CAMPAIGN, "preferred_channel": "Email"})
    assert response.json() == {"status": "blocked", "reason": "channel_not_whatsapp"}
    assert WaqLead.objects.get().block_reason == "channel_not_whatsapp"
    assert queued == []


def test_wa_not_allowed_still_wins_over_the_channel(client, queued):
    _flow(whatsapp_channel_only=True)
    body = {
        **BODY,
        "campaign_id": CAMPAIGN,
        "preferred_channel": "Email",
        "wa_allowed": False,
        "wa_reason": "prefers_email",
    }
    response = post(client, body=body)
    assert response.json() == {"status": "blocked", "reason": "prefers_email"}
    assert queued == []


def test_channel_blocked_lead_is_never_sent_by_the_gate(client, queued, django_capture_on_commit_callbacks):
    from separator.waq import gate

    _flow(whatsapp_channel_only=True)
    with django_capture_on_commit_callbacks(execute=True):
        post(client, body={**BODY, "campaign_id": CAMPAIGN, "preferred_channel": "Telegram"})
    lead = WaqLead.objects.get()
    result = gate._gate(lead.id, gate.KIND_CONFIRMATION)
    assert result.status == "skipped"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_BLOCKED and lead.block_reason == "channel_not_whatsapp"
    assert lead.confirmation_attempted_at is None


def test_channel_reason_has_a_trace_text():
    from separator.waq import trace

    assert trace.reason_text("channel_not_whatsapp") == "клиент выбрал не WhatsApp"


# ------------------------- 10.12: client_timezone (the browser's zone) never rejects a lead

_UK = "+447400123456"


def test_client_timezone_is_kept_with_the_lead(client, queued):
    body = {**BODY, "deal_id": 7001, "phone": "+79161234567", "client_timezone": "Europe/London"}
    assert post(client, body).status_code == 202
    lead = WaqLead.objects.get(deal_id=7001)
    assert lead.payload["client_timezone"] == "Europe/London"
    assert localtime.client_timezone_with_source(lead.phone, lead.payload) == (
        localtime.ZoneInfo("Europe/London"),
        localtime.SOURCE_BROWSER,
    )


@pytest.mark.parametrize(
    "value", ["missing", "", None, 123, ["x"], "x" * 500, "Not/AZone", {"tz": "Asia/Tokyo"}, True, "Etc/UTC"]
)
def test_unusable_client_timezone_is_accepted_and_the_number_decides(client, queued, value):
    body = {**BODY, "deal_id": 7002, "phone": _UK}
    if value != "missing":
        body["client_timezone"] = value
    response = post(client, body)
    assert response.status_code == 202
    assert response.json() == {"status": "queued"}
    lead = WaqLead.objects.get(deal_id=7002)
    assert localtime.client_timezone_with_source(lead.phone, lead.payload) == (
        localtime.ZoneInfo("Europe/London"),
        localtime.SOURCE_PHONE,
    )


def test_admin_shows_the_customer_zone_and_an_ignored_value(admin_client, client, queued):
    from separator.waq import warmup

    post(client, {**BODY, "deal_id": 7003, "phone": "+79161234567", "client_timezone": "Europe/London"})
    post(client, {**BODY, "deal_id": 7004, "phone": _UK, "client_timezone": "Etc/UTC"})
    by_browser = WaqLead.objects.get(deal_id=7003)
    page = admin_client.get(reverse("admin:waq_waqlead_change", args=[by_browser.pk])).content.decode()
    assert "Europe/London (by browser)" in page
    utc = WaqLead.objects.get(deal_id=7004)
    page = admin_client.get(reverse("admin:waq_waqlead_change", args=[utc.pk])).content.decode()
    assert "Europe/London (by phone); client_timezone &#x27;Etc/UTC&#x27; ignored" in page
    dialogue = warmup.create_dialogue(by_browser, by_browser.received_at)
    page = admin_client.get(reverse("admin:waq_waqdialogue_change", args=[dialogue.pk])).content.decode()
    assert "Europe/London (by browser)" in page
