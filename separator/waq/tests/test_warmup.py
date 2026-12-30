"""Warmup dialogue after "Yes": start, buttons and actions, form, plan, free
text (LLM mocked), nudge, operator takeover, hooks, journal. Every Graph,
Bitrix, Telegram and Anthropic call is a fake."""

import copy
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone

from separator.waq import agent, classify, hooks, homes, journal, notify, scenario, tasks, transcript, warmup
from separator.waq.models import WaqDialogue, WaqEvent, WaqFlow, WaqLead, WaqMessage, WaqPhone

from .conftest import CUSTOMER, CUSTOMER_2, make_flow, make_flow_lead
from .test_reply import bot, comments_of, interactive_tap, llm, notified, text_message, waiting_lead  # noqa: F401

pytestmark = pytest.mark.django_db

FIXTURES = Path(__file__).parent / "fixtures"
SALALAH_VILLA = {"community_slug": "hawana-salalah", "property_type": "Villa", "request": "", "house_name": ""}
SIFAH_VILLA = {"community_slug": "jebel-sifah", "property_type": "Villa", "request": "", "house_name": ""}
# A lead from the home page (no resort's page): the only one offered the other resort.
HOME_VILLA = {"community_slug": "", "property_type": "Villa", "request": "", "house_name": ""}


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def fresh_stock():
    stock = load("warmup_homes.json")
    stock["price_date"] = timezone.localdate().isoformat()
    return stock


@pytest.fixture()
def queued(monkeypatch):
    calls = []
    for name in ("warmup_start", "warmup_bridge", "process_dialogue", "warmup_operator"):
        task = getattr(tasks, name)
        monkeypatch.setattr(task, "apply_async", lambda *a, _n=name, **kw: calls.append((_n, kw)))
    return calls


@pytest.fixture()
def uploads(monkeypatch):
    """Fake media.jpeg_media_id: records the url, answers with an id (or None)."""
    from separator.waq import media

    seen = []

    def fake(phone, url):
        seen.append(url)
        return fake.answer

    fake.answer = "media-id-1"
    fake.seen = seen
    monkeypatch.setattr(media, "jpeg_media_id", fake)
    return fake


@pytest.fixture()
def wflow(bot):
    bot.cfg.button_yes_texts = "Test Yes Label"
    bot.cfg.button_no_texts = "Test No Label"
    bot.cfg.save()
    return make_flow(
        qualified_stage_id="C1:FLOW_STAGE",
        responsible_user_id=5,
        reply_qual="FLOW-QUAL",
        reply_qual_question="FLOW-QUESTION",
        reply_stop="FLOW-STOP",
        warmup_enabled=True,
        warmup_script=load("warmup_script.json"),
        warmup_homes=fresh_stock(),
        warmup_facts="FACTS: test facts",
        warmup_banned="guaranteed\nshareholder",
        warmup_booked_stage_id="C1:BOOKED",
        warmup_booked_responsible_id=31,
        notify_bitrix_user_id=9,
    )


@pytest.fixture()
def w(bot, wflow, queued, uploads, notified):
    class W:
        pass

    ns = W()
    ns.bot, ns.flow, ns.queued, ns.uploads, ns.notified = bot, wflow, queued, uploads, notified
    return ns


def dialogue_for(flow, payload=None, phone=CUSTOMER, **fields):
    lead = make_flow_lead(
        flow,
        phone=phone,
        state=WaqLead.STATE_QUALIFIED,
        confirmation_attempted_at=timezone.now() - timedelta(hours=1),
        confirmation_sent_at=timezone.now() - timedelta(hours=1),
        replied_at=timezone.now(),
        payload=payload if payload is not None else dict(SALALAH_VILLA),
    )
    values = {"state": WaqDialogue.STATE_ACTIVE, "last_inbound_at": timezone.now()}
    values.update(fields)
    dialogue = warmup.create_dialogue(lead, timezone.now())
    WaqDialogue.objects.filter(pk=dialogue.pk).update(**values)
    dialogue.refresh_from_db()
    return dialogue


def payloads(bot):
    return [call["payload"] for call in bot.graph.calls if call["endpoint"].endswith("/messages")]


def last(bot):
    return payloads(bot)[-1]


def body_of(payload):
    if payload["type"] == "text":
        return payload["text"]["body"]
    if payload["type"] == "interactive":
        return payload["interactive"]["body"]["text"]
    return payload[payload["type"]].get("caption", "")


def node_text(flow, node_id, **values):
    values.setdefault("tz", warmup.tz_label(flow.warmup_script, CUSTOMER))
    return scenario.render(flow.warmup_script["nodes"][node_id]["text"], values)


def button_ids(payload):
    return [b["reply"]["id"] for b in payload["interactive"]["action"]["buttons"]]


def tap(button_id, title="Some Title", message_id="wamid.D1"):
    return interactive_tap(button_id, title, message_id)


def state(dialogue):
    dialogue.refresh_from_db()
    return dialogue.state


def booking_of(dialogue):
    """The dialogue's booking without the hand-over mark (requested_at: when
    a call button handed the deal over, see test_warmup_call.py)."""
    dialogue.refresh_from_db()
    return {k: v for k, v in dialogue.booking.items() if k != "requested_at"}


def local_now(phone=CUSTOMER, payload=None):
    return warmup.local_now(phone, payload)


# ----------------------------------------------------------------------- start


def test_yes_in_a_warmup_flow_creates_the_dialogue_and_sends_no_reply_qual(w):
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow, payload=dict(SALALAH_VILLA))
    assert tasks.process_reply(lead.id, {"id": "wamid.Y", "type": "button", "text": "x", "payload": "waq:yes"}) == (
        "qualified"
    )
    assert payloads(w.bot) == []  # no FLOW-QUAL
    dialogue = WaqDialogue.objects.get(lead=lead)
    assert dialogue.state == WaqDialogue.STATE_ACTIVE and dialogue.inbound_count == 0
    assert dialogue.flow_id == w.flow.id and dialogue.phone == CUSTOMER
    assert w.queued == [("warmup_start", {"args": [dialogue.id, None], "argsrepr": "(redacted)", "kwargsrepr": "{}"})]
    # Deal moved and commented exactly as without warmup.
    methods = [method for method, _ in w.bot.bitrix]
    assert "crm.deal.update" in methods
    assert any(c.startswith("AI: КВАЛ") for c in comments_of(w.bot))


def test_question_in_a_warmup_flow_goes_to_the_start_task_not_to_a_notification(w, llm):
    llm.label = classify.QUAL_QUESTION
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow)
    tasks.process_reply(lead.id, text_message("What is the payment plan?"))
    dialogue = WaqDialogue.objects.get(lead=lead)
    assert w.queued[0][1]["args"] == [dialogue.id, "What is the payment plan?"]
    assert payloads(w.bot) == []
    assert not [n for n in w.notified if n[1] == notify.KIND_QUESTION]


def test_flow_without_warmup_and_lead_without_flow_are_unchanged(w):
    plain = make_flow(campaign_id="90000000002", reply_qual="PLAIN-QUAL")
    lead = waiting_lead(campaign_id=plain.campaign_id, flow=plain)
    tasks.process_reply(lead.id, {"id": "wamid.P", "type": "button", "text": "x", "payload": "waq:yes"})
    assert [body_of(p) for p in payloads(w.bot)] == ["PLAIN-QUAL"]
    no_flow = waiting_lead(phone=CUSTOMER_2)
    tasks.process_reply(no_flow.id, {"id": "wamid.Q", "type": "button", "text": "x", "payload": "waq:yes"})
    assert [body_of(p) for p in payloads(w.bot)] == ["PLAIN-QUAL", "QUAL-TEXT"]
    assert not WaqDialogue.objects.exists()
    assert w.queued == []


def test_warmup_switched_off_or_not_a_test_number_keeps_the_old_reply(w):
    w.flow.test_phones = CUSTOMER_2
    w.flow.save()
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow)
    tasks.process_reply(lead.id, {"id": "wamid.Y", "type": "button", "text": "x", "payload": "waq:yes"})
    assert [body_of(p) for p in payloads(w.bot)] == ["FLOW-QUAL"]
    assert not WaqDialogue.objects.exists()


def test_start_sends_the_carousel_then_queues_the_bridge(w, django_capture_on_commit_callbacks):
    dialogue = dialogue_for(w.flow, {**SALALAH_VILLA, "property_type": "Twin villa"})
    with django_capture_on_commit_callbacks(execute=True):
        assert warmup.start(dialogue.id) == "started"
    payload = last(w.bot)
    interactive = payload["interactive"]
    assert payload["type"] == "interactive" and interactive["type"] == "carousel"
    assert interactive["body"]["text"] == w.flow.warmup_script["carousel"]["caption"]
    cards = interactive["action"]["cards"]
    assert len(cards) == 3  # one home type: its lots, at most three
    first = cards[0]
    assert first["type"] == "button" and first["card_index"] == 0
    assert first["header"] == {"type": "image", "image": {"link": homes.find_card(w.flow.warmup_homes, "salalah-10")
                                                          .home["card_image"]}}
    assert [b["quick_reply"]["id"] for b in first["action"]["buttons"]] == ["waq:pdf:salalah-10~0", "waq:book:salalah-10~0"]
    assert [b["type"] for b in first["action"]["buttons"]] == ["quick_reply", "quick_reply"]
    assert [b["quick_reply"]["title"] for b in first["action"]["buttons"]] == ["PDF & floor plan", "Book a call"]
    assert all(len(card["body"]["text"]) <= 160 for card in cards)
    dialogue.refresh_from_db()
    assert dialogue.carousel_wamid.startswith("wamid.TEST")
    assert dialogue.homes_shown[0] == "salalah-10~0" and dialogue.communities_shown == ["hawana-salalah"]
    assert w.queued == [("warmup_bridge", {"args": [dialogue.id], "argsrepr": "(redacted)", "kwargsrepr": "{}",
                                           "countdown": 7})]
    # The operator sees the carousel and the note; the journal has it.
    shown = [entry["args"][2] for entry in w.bot.open_line]
    assert shown[0].startswith(w.flow.warmup_script["carousel"]["caption"] + "\nКарусель: One-bedroom twin villa — $294,862")
    assert shown[1] == w.flow.warmup_script["openline_notes"]["start"]
    row = WaqMessage.objects.get(kind=WaqMessage.KIND_DIALOGUE)
    assert row.direction == "out" and row.wamid == dialogue.carousel_wamid and "Карусель:" in row.text


def test_one_home_goes_as_an_image_message_with_the_card_buttons(w):
    stock = fresh_stock()
    for home in stock["homes"]:
        if home["id"] != "sifah-raya":
            home["available"] = False
    w.flow.warmup_homes = stock
    w.flow.save()
    dialogue = dialogue_for(w.flow, dict(SIFAH_VILLA))
    warmup.start(dialogue.id)
    payload = last(w.bot)
    assert payload["interactive"]["type"] == "button"
    assert payload["interactive"]["header"] == {"type": "image", "image": {"id": "media-id-1"}}
    assert button_ids(payload) == ["waq:pdf:sifah-raya", "waq:book:sifah-raya"]
    text = body_of(payload)
    assert "*Single-storey villa on golf or park - Raya*" in text and "{" not in text
    assert w.uploads.seen == [stock["homes"][-1]["card_image"]]
    assert w.queued[-1][0] == "warmup_bridge"


@pytest.mark.parametrize(
    "payload, caption_key",
    [
        ({**SIFAH_VILLA, "timing": "Ready now"}, "closest_caption"),  # no exact match
        ({**SIFAH_VILLA, "property_type": "Apartment", "timing": "Ready now"}, "caption"),
        ({**SIFAH_VILLA, "property_type": "Unknown"}, "caption"),
        ({**SIFAH_VILLA, "property_type": "Chalet"}, "closest_caption"),  # no chalets in Sifah
    ],
)
def test_caption_depends_on_an_exact_match(w, payload, caption_key):
    dialogue = dialogue_for(w.flow, payload)
    warmup.start(dialogue.id)
    assert last(w.bot)["interactive"]["body"]["text"] == w.flow.warmup_script["carousel"][caption_key]


def test_closest_without_closest_caption_uses_caption(w):
    del w.flow.warmup_script["carousel"]["closest_caption"]
    w.flow.save()
    dialogue = dialogue_for(w.flow, {**SIFAH_VILLA, "timing": "Ready now"})
    warmup.start(dialogue.id)
    assert last(w.bot)["interactive"]["body"]["text"] == w.flow.warmup_script["carousel"]["caption"]


@pytest.mark.parametrize("problem", ["stale", "empty", "none"])
def test_no_carousel_falls_back_to_reply_qual(w, problem):
    stock = fresh_stock()
    if problem == "stale":
        stock["price_date"] = (timezone.localdate() - timedelta(days=30)).isoformat()
    elif problem == "empty":
        stock = {}
    else:
        for home in stock["homes"]:
            if home["community"] == "jebel-sifah":
                home["available"] = False
    w.flow.warmup_homes = stock
    w.flow.save()
    dialogue = dialogue_for(w.flow, dict(SIFAH_VILLA))
    assert warmup.start(dialogue.id) == "fallback"
    assert [body_of(p) for p in payloads(w.bot)] == ["FLOW-QUAL"]
    assert state(dialogue) == WaqDialogue.STATE_FALLBACK
    reason = {"stale": homes.PROBLEM_STALE, "empty": homes.PROBLEM_NO_STOCK, "none": homes.PROBLEM_NO_HOMES}[problem]
    assert f"AI: карусель не собрана: {reason}" in comments_of(w.bot)
    assert any(kind == notify.KIND_WARMUP and reason in text for _, kind, text in w.notified)
    assert any("carousel not built" in alert for alert in w.bot.alerts)
    assert w.flow.warmup_script["openline_notes"]["fallback"] in [e["args"][2] for e in w.bot.open_line]
    assert w.queued == []  # no bridge
    # The bot is out: a later message gets nothing.
    assert warmup.process(dialogue.id, text_message("hello?", "wamid.Z")) == "silent: fallback"


def test_start_with_a_question_answers_it_instead_of_the_bridge(w):
    dialogue = dialogue_for(w.flow)
    warmup.start(dialogue.id, "Can I pay in euros?")
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert any(kind == notify.KIND_QUESTION and "Can I pay in euros?" in text for _, kind, text in w.notified)
    assert [name for name, _ in w.queued] == []


def test_bridge_once_and_only_to_the_silent(w):
    dialogue = dialogue_for(w.flow)
    assert warmup.bridge(dialogue.id) == warmup.SENT
    assert body_of(last(w.bot)) == node_text(w.flow, "bridge")
    assert button_ids(last(w.bot)) == ["waq:go:why", "waq:go:pay", "waq:go:coasts"]
    assert warmup.bridge(dialogue.id) == warmup.BLOCKED
    other = dialogue_for(w.flow, phone=CUSTOMER_2, inbound_count=1)
    assert warmup.bridge(other.id) == warmup.BLOCKED
    assert len(payloads(w.bot)) == 1


# ------------------------------------------------------------- buttons, actions


def test_node_button_sends_the_node_and_counts_the_inbound(w):
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:why")) == warmup.SENT
    payload = last(w.bot)
    assert body_of(payload) == node_text(w.flow, "why")
    assert button_ids(payload) == ["waq:go:pay", "waq:go:@call", "waq:go:notready"]
    dialogue.refresh_from_db()
    assert dialogue.inbound_count == 1
    assert [b["title"] for b in dialogue.last_buttons[:3]] == ["Payment & buying", "Choose call time", "Not ready yet"]
    # The same message again changes nothing.
    assert warmup.process(dialogue.id, tap("waq:go:why")) == "duplicate"
    assert len(payloads(w.bot)) == 1


def test_typed_button_title_counts_as_the_tap(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:bridge", message_id="wamid.A"))
    warmup.process(dialogue.id, text_message("  compare TWO coasts ", "wamid.B"))
    assert body_of(last(w.bot)) == node_text(w.flow, "coasts")


def test_call_without_a_form_sends_the_fallback_with_slots(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call"))
    payload = last(w.bot)
    assert body_of(payload) == node_text(w.flow, "call_fallback")
    assert button_ids(payload) == ["waq:go:@slot:0", "waq:go:@slot:1", "waq:go:notready"]


def test_call_with_a_published_form(w):
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = "CHOOSE_TIME"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call"))
    assert last(w.bot) == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": CUSTOMER.lstrip("+"),
        "type": "interactive",
        "interactive": {
            "type": "flow",
            "body": {"text": node_text(w.flow, "call")},
            "action": {
                "name": "flow",
                "parameters": {
                    "flow_message_version": "3",
                    "flow_id": "1234567890",
                    "flow_cta": "Choose a time",
                    "flow_action": "navigate",
                    "flow_action_payload": {"screen": "CHOOSE_TIME"},
                    "flow_token": f"waq:{dialogue.id}",
                },
            },
        },
    }


def test_draft_form_only_to_test_numbers(w):
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = "BOOK_CALL"
    w.flow.warmup_call_flow_mode = "draft"
    w.flow.save()
    stranger = dialogue_for(w.flow)
    warmup.process(stranger.id, tap("waq:go:@call", message_id="wamid.S"))
    assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback")
    w.flow.test_phones = f"{CUSTOMER}\n{CUSTOMER_2}"
    w.flow.save()
    tester = dialogue_for(w.flow, phone=CUSTOMER_2)
    warmup.process(tester.id, tap("waq:go:@call", message_id="wamid.T"))
    parameters = last(w.bot)["interactive"]["action"]["parameters"]
    assert parameters["mode"] == "draft" and parameters["flow_action_payload"] == {"screen": "BOOK_CALL"}


def test_form_without_a_screen_is_not_available(w):
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = ""
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call"))
    assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback")


def test_flow_data_fills_tz_and_dates_in_the_customers_zone(w):
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = "BOOK_CALL"
    w.flow.warmup_script["flow_data"] = {
        "tz_label": "Times in {tz}",
        "min_date": "{min_date}",
        "max_date": "{max_date}",
        "times": [{"id": "09:00", "title": "09:00"}],
        "slots": 4,
    }
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call"))
    data = last(w.bot)["interactive"]["action"]["parameters"]["flow_action_payload"]["data"]
    today = timezone.now().astimezone(warmup.localtime.display_timezone(CUSTOMER)).date()
    assert data == {
        "tz_label": "Times in " + warmup.tz_label(w.flow.warmup_script, CUSTOMER),
        "min_date": (today + timedelta(days=1)).isoformat(),
        "max_date": (today + timedelta(days=14)).isoformat(),
        "times": [{"id": "09:00", "title": "09:00"}],
        "slots": 4,
    }
    bad = copy.deepcopy(w.flow.warmup_script)
    bad["flow_data"] = {"x": "{day}"}
    assert any("flow_data.x" in error for error in scenario.validate(bad))


def test_tz_label_default_is_the_city_only(w):
    script = {k: v for k, v in w.flow.warmup_script.items() if k != "tz_label"}
    assert warmup.tz_label(script, "+447400123456") == "London"
    assert warmup.tz_label({"tz_label": "{city} time"}, "+447400123456") == "London time"


@pytest.mark.parametrize(
    "phone, zone",
    [
        ("+447400123456", "Europe/London"),  # a UK mobile: not Guernsey
        ("+442079460000", "Europe/London"),
        ("+79161234567", "Europe/Moscow"),  # not Almaty
        ("+919812345678", "Asia/Kolkata"),  # not the old Calcutta
        ("+393123456789", "Europe/Rome"),
        ("+971501234567", "Asia/Dubai"),
    ],
)
def test_display_timezone(phone, zone):
    assert warmup.localtime.display_timezone(phone).key == zone


def test_slot_button_books_the_call(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", message_id="wamid.A"))
    assert warmup.process(dialogue.id, tap("waq:go:@slot:1", "whatever", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Tomorrow afternoon")
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_BOOKED and dialogue.booked_at
    assert booking_of(dialogue) == {"slot": "Tomorrow afternoon", "home": ""}
    assert dialogue.booking["requested_at"]  # handed over by the @call tap
    # The stage and the responsible changed once, at the @call tap.
    updates = [data for method, data in w.bot.bitrix if method == "crm.deal.update"]
    assert updates == [{"id": dialogue.deal_id, "fields": {"STAGE_ID": "C1:BOOKED", "ASSIGNED_BY_ID": 31}}]
    assert ("crm.contact.update", {"id": "501", "fields": {"ASSIGNED_BY_ID": 31}}) in w.bot.bitrix
    zone = warmup.localtime.display_timezone(CUSTOMER).key
    assert (
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: Tomorrow afternoon ({zone}) · у клиента сейчас {local_now()}"
        in comments_of(w.bot)
    )
    assert len([k for _, k, _t in w.notified if k == notify.KIND_BOOKED]) == 2
    assert w.flow.warmup_script["openline_notes"]["booked"] in [e["args"][2] for e in w.bot.open_line]
    # The bot is out after the booking.
    assert warmup.process(dialogue.id, text_message("thanks", "wamid.C")) == "silent: booked"


def test_form_answer_books_with_the_form_values(w):
    w.flow.warmup_script["form_fields"] = {"day": "date", "time": "slot", "format": "format"}
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    WaqDialogue.objects.filter(pk=dialogue.pk).update(book_card_id="salalah-10~1")
    form = {"date": "2026-12-11", "slot": "10:30", "format": "Zoom", "flow_token": f"waq:{dialogue.id}"}
    message = {"id": "wamid.F", "type": "interactive", "text": hooks.FORM_TEXT, "payload": "waq:form", "form": form}
    assert warmup.process(dialogue.id, message) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked", day="Fri 11 Dec", time="10:30", format="Zoom")
    dialogue.refresh_from_db()
    assert dialogue.booking == {"form": form, "home": "One-bedroom twin villa"}
    zone = warmup.localtime.display_timezone(CUSTOMER).key
    # No call button before the form: this is the first call request.
    assert (
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время: Fri 11 Dec, 10:30, Zoom ({zone})"
        f" · у клиента сейчас {local_now()} · дом: One-bedroom twin villa"
    ) in comments_of(w.bot)
    assert not WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__step="form token mismatch").exists()


def test_form_with_the_real_field_names_shows_the_day_as_a_date(w):
    """The Meta form: CalendarPicker `day` (YYYY-MM-DD), ChipsSelector `time`,
    RadioButtonsGroup `method` (form_fields: format -> method)."""
    dialogue = dialogue_for(w.flow)
    form = {"day": "2026-12-10", "time": "09:00", "method": "Google Meet", "flow_token": f"waq:{dialogue.id}"}
    warmup.process(dialogue.id, {"id": "wamid.F", "type": "interactive", "payload": "waq:form", "form": form})
    assert body_of(last(w.bot)) == node_text(w.flow, "booked", day="Thu 10 Dec", time="09:00", format="Google Meet")
    assert "2026-12-10" not in body_of(last(w.bot))


def test_form_without_the_fields_the_node_needs_is_not_answered_but_booked(w):
    dialogue = dialogue_for(w.flow)
    message = {"id": "wamid.F", "type": "interactive", "payload": "waq:form", "form": {"x": "1", "flow_token": "waq:0"}}
    assert warmup.process(dialogue.id, message) == "booked (misconfigured)"
    assert payloads(w.bot) == []
    assert state(dialogue) == WaqDialogue.STATE_BOOKED
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_MISCONFIGURED).exists()
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__step="form token mismatch").exists()
    assert any(kind == notify.KIND_WARMUP for _, kind, _t in w.notified)


def test_booking_with_a_failing_deal_update(w):
    w.bot.failing.add("crm.deal.update")
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@slot:0", message_id="wamid.A"))
    assert any(kind == notify.KIND_DEAL_NOT_UPDATED and warmup.BOOKED_NOT_UPDATED in text
               for _, kind, text in w.notified)
    assert any("deal was not updated" in alert for alert in w.bot.alerts)


def test_notready_has_call_and_stop_and_both_taps_work(w):
    """No subscription: "Not ready yet" offers a call or no more messages."""
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:notready", message_id="wamid.A")) == warmup.SENT
    payload = last(w.bot)
    assert body_of(payload) == node_text(w.flow, "notready")
    assert button_ids(payload) == ["waq:go:@call", "waq:go:@stop"]
    warmup.process(dialogue.id, tap("waq:go:@call", message_id="wamid.B"))
    assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback")
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE
    other = dialogue_for(w.flow, phone=CUSTOMER_2)
    warmup.process(other.id, tap("waq:go:notready", message_id="wamid.C"))
    assert warmup.process(other.id, tap("waq:go:@stop", message_id="wamid.D")) == "stopped (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "stop_done")
    assert state(other) == WaqDialogue.STATE_STOPPED


def test_a_stale_updates_tap_is_an_unknown_action(w):
    """@updates is gone: a tap of an old button sends nothing and changes nothing."""
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:@updates", message_id="wamid.A")) == "unknown action"
    assert payloads(w.bot) == []
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE


@pytest.mark.parametrize("message", [tap("waq:go:@stop"), text_message(" Stop "), text_message("UNSUBSCRIBE")])
def test_stop_opts_out_and_answers_once(w, message):
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, message) == "stopped (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "stop_done")
    phone = WaqPhone.objects.get(phone=CUSTOMER)
    assert phone.opted_out and phone.opt_out_reason == "stop"
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_STOP).count() == 1
    assert state(dialogue) == WaqDialogue.STATE_STOPPED
    assert "AI: клиент попросил больше не писать" in comments_of(w.bot)
    assert warmup.process(dialogue.id, text_message("hi", "wamid.after")) == "silent: stopped"
    assert len(payloads(w.bot)) == 1


def test_stop_with_an_empty_node_text_uses_reply_stop(w):
    w.flow.warmup_script["nodes"]["stop_done"]["text"] = ""
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@stop"))
    assert body_of(last(w.bot)) == "FLOW-STOP"


def test_other_coast_sends_the_other_resort(w):
    dialogue = dialogue_for(
        w.flow, dict(HOME_VILLA), homes_shown=["salalah-10~0"], communities_shown=["hawana-salalah"]
    )
    warmup.process(dialogue.id, tap("waq:go:@other_coast"))
    interactive = last(w.bot)["interactive"]
    assert interactive["type"] == "carousel"
    assert "*Jebel Sifah*" in interactive["body"]["text"]
    assert len(interactive["action"]["cards"]) == 5
    dialogue.refresh_from_db()
    assert dialogue.communities_shown == ["hawana-salalah", "jebel-sifah"]
    assert len(dialogue.homes_shown) == 6


def test_other_coast_without_homes_holds_and_notifies(w):
    stock = fresh_stock()
    for home in stock["homes"]:
        if home["community"] == "jebel-sifah":
            home["available"] = False
    w.flow.warmup_homes = stock
    w.flow.save()
    dialogue = dialogue_for(w.flow, dict(HOME_VILLA), communities_shown=["hawana-salalah"])
    warmup.process(dialogue.id, tap("waq:go:@other_coast"))
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert any(warmup.NOTICE_NO_OTHER_COAST in text for _, _k, text in w.notified)


def test_human_answers_then_the_bot_is_out(w, django_capture_on_commit_callbacks):
    dialogue = dialogue_for(w.flow)
    w.flow.warmup_llm_enabled = False
    w.flow.save()
    with django_capture_on_commit_callbacks(execute=True):
        warmup.process(dialogue.id, text_message("What about parking?", "wamid.Q"))
    warmup.process(dialogue.id, tap("waq:go:@human", message_id="wamid.H"))
    assert body_of(last(w.bot)) == node_text(w.flow, "human_done")
    assert state(dialogue) == WaqDialogue.STATE_HUMAN
    human = [text for _, kind, text in w.notified if kind == notify.KIND_HUMAN]
    assert human and "What about parking?" in human[0]
    assert w.flow.warmup_script["openline_notes"]["human"] in [e["args"][2] for e in w.bot.open_line]
    count = len(payloads(w.bot))
    assert warmup.process(dialogue.id, text_message("hello", "wamid.later")) == "silent: human"
    assert len(payloads(w.bot)) == count


def test_repeated_yes_and_no_after_qualification(w):
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, {"id": "wamid.Y2", "type": "button", "payload": "waq:yes", "text": "x"}) == (
        "repeated yes"
    )
    assert warmup.process(dialogue.id, {"id": "wamid.N2", "type": "button", "payload": "waq:no", "text": "x"}) == (
        "no after qualification"
    )
    assert payloads(w.bot) == []
    assert warmup.COMMENT_NO_AFTER_QUAL in comments_of(w.bot)
    assert any(warmup.COMMENT_NO_AFTER_QUAL in text for _, _k, text in w.notified)


@pytest.mark.parametrize("mtype", ["image", "voice", "sticker", "location"])
def test_media_goes_to_a_person(w, mtype):
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, {"id": f"wamid.M{mtype}", "type": mtype}) == "media"
    assert payloads(w.bot) == []
    assert comments_of(w.bot) == [warmup.COMMENT_MEDIA]
    assert len([n for n in w.notified if warmup.COMMENT_MEDIA in n[2]]) == 1


# ------------------------------------------------------------- plan and booking


def test_pdf_button_sends_the_plan_as_a_jpeg_image_then_the_plan_node(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:pdf:salalah-10~2"))
    image, node = payloads(w.bot)
    assert image["type"] == "image" and image["image"]["id"] == "media-id-1"
    assert image["image"]["caption"].startswith("One-bedroom twin villa · Lubana Island")
    assert w.uploads.seen == ["https://muriya.photon.estate/muriya-assets/salalah/plan-10.webp"]
    # The plan node gets the tapped lot's own fields (its garden).
    assert body_of(node) == "TEST PLAN (One-bedroom twin villa - 70 m² + 189 m² garden, Keys in 36 mo)."


def test_plan_node_with_an_empty_garden_has_no_dangling_parts(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:pdf:salalah-02"))  # Amazi chalet: garden_or_plot ""
    assert body_of(last(w.bot)) == "TEST PLAN (One-bedroom chalet with study - 79 m², Keys in 36 mo)."


def test_pdf_link_goes_as_a_document(w):
    stock = fresh_stock()
    stock["homes"][1]["pdf"] = "https://muriya.photon.estate/offer.pdf"
    w.flow.warmup_homes = stock
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:pdf:salalah-10"))
    document = payloads(w.bot)[0]
    assert document["type"] == "document"
    assert document["document"]["link"] == "https://muriya.photon.estate/offer.pdf"
    assert document["document"]["filename"] == "One-bedroom twin villa.pdf"
    assert w.uploads.seen == []


def test_failed_upload_or_no_plan_sends_only_the_text(w):
    w.uploads.answer = None
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:pdf:salalah-02", message_id="wamid.A"))
    assert [p["type"] for p in payloads(w.bot)] == ["interactive"]
    # Nothing could be sent: plan_missing; the record has no release lines,
    # their line is dropped.
    assert body_of(last(w.bot)) == (
        "TEST PLAN_MISSING *One-bedroom chalet with study (Amazi)* - *$299,996 (OMR 115,383)* (Keys in 36 mo)."
        "\n\nTEST PLAN_MISSING END"
    )
    warmup.process(dialogue.id, tap("waq:pdf:sifah-raya", message_id="wamid.B"))  # no plan on the site
    assert [p["type"] for p in payloads(w.bot)] == ["interactive", "interactive"]
    raya = homes.find_card(w.flow.warmup_homes, "sifah-raya").home
    assert body_of(last(w.bot)) == (
        "TEST PLAN_MISSING *Single-storey villa on golf or park (Raya)* - *$516,506 (OMR 198,656)* (Keys in 18 mo)."
        f"\n{raya['release_line']} {raya['release_detail']}\n\nTEST PLAN_MISSING END"
    )


def test_unknown_placeholder_in_a_plan_node_still_blocks(w):
    script = copy.deepcopy(w.flow.warmup_script)
    script["nodes"]["plan_missing"]["text"] = "X {nobody}"
    type(w.flow).objects.filter(pk=w.flow.pk).update(warmup_script=script)
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:pdf:sifah-raya")) == warmup.MISCONFIGURED
    assert payloads(w.bot) == []


def test_plan_missing_node_when_there_is_nothing_to_send(w):
    w.flow.warmup_script["nodes"]["plan_missing"] = {"text": "NO-PLAN {home_label}", "buttons": []}
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:pdf:sifah-raya"))
    assert body_of(last(w.bot)) == "NO-PLAN Single-storey villa on golf or park · Raya"


def test_book_a_call_on_a_card_keeps_the_card(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:book:salalah-06~1", message_id="wamid.A"))
    assert body_of(last(w.bot)) == node_text(
        w.flow, "card_call_fallback", home_label="Three-bedroom villa, single storey · Lubana Island"
    )
    warmup.process(dialogue.id, tap("waq:go:@slot:0", message_id="wamid.B"))
    assert booking_of(dialogue) == {"slot": "Tomorrow morning", "home": "Three-bedroom villa, single storey"}


# ------------------------------------------------------------- send conditions


def test_closed_window_sends_nothing(w):
    dialogue = dialogue_for(w.flow)
    WaqDialogue.objects.filter(pk=dialogue.pk).update(last_inbound_at=timezone.now() - timedelta(hours=23, minutes=56))
    assert warmup.bridge(dialogue.id) == warmup.BLOCKED
    assert payloads(w.bot) == []
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__reason="24 h window closed").exists()


def test_manual_stop_warmup_off_stop_list_and_test_numbers_block(w):
    dialogue = dialogue_for(w.flow)
    for change, reason in (
        ({"enabled": False}, "manual stop"),
        ({"warmup_enabled": False}, "warmup off"),
        ({"test_phones": CUSTOMER_2}, "not a test number"),
    ):
        type(w.flow).objects.filter(pk=w.flow.pk).update(**change)
        assert warmup.send_node(dialogue.id, "why").detail == reason
        type(w.flow).objects.filter(pk=w.flow.pk).update(enabled=True, warmup_enabled=True, test_phones="")
    WaqPhone.objects.create(phone=CUSTOMER, opted_out=True)
    assert warmup.send_node(dialogue.id, "why").detail == "stop list"
    assert payloads(w.bot) == []


def test_operator_state_blocks_every_send(w):
    dialogue = dialogue_for(w.flow, state=WaqDialogue.STATE_OPERATOR)
    assert warmup.process(dialogue.id, tap("waq:go:why")) == "silent: operator"
    assert warmup.bridge(dialogue.id) == warmup.BLOCKED
    assert payloads(w.bot) == []


def test_a_script_broken_from_the_shell_is_caught_before_sending(w):
    script = copy.deepcopy(w.flow.warmup_script)
    del script["nodes"]["bot"]
    type(w.flow).objects.filter(pk=w.flow.pk).update(warmup_script=script)
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:why")) == warmup.MISCONFIGURED
    assert payloads(w.bot) == []
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_MISCONFIGURED)
    assert "nodes.bot" in event.data["detail"]
    assert any(kind == notify.KIND_WARMUP for _, kind, _t in w.notified)
    assert any("warmup message not sent" in alert for alert in w.bot.alerts)


def test_graph_error_is_recorded_not_retried(w):
    w.bot.graph.error = "boom"
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:why")) == warmup.FAILED
    assert len(w.bot.graph.calls) == 1
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_REPLY_ERROR).exists()
    assert any("send failed" in alert for alert in w.bot.alerts)
    assert w.bot.open_line == []


# ------------------------------------------------------------------- free text


@pytest.fixture()
def model(monkeypatch):
    seen = []

    def fake(facts, past, question, lead):
        seen.append({"facts": facts, "past": past, "question": question, "prompt": agent.build_prompt(facts, past, question, lead)})
        if isinstance(fake.answer, Exception):
            raise fake.answer
        return {"action": "answer", "text": "", "when": "", "reason": "", **fake.answer}

    fake.answer = {"action": "answer", "text": "Prices include 5% VAT."}
    fake.seen = seen
    monkeypatch.setattr(agent, "reply", fake)
    return fake


@pytest.fixture()
def llm_on(w, model):
    w.flow.warmup_llm_enabled = True
    w.flow.save()
    w.model = model
    return w


def test_llm_answer_with_buttons_and_disclosure_only_on_the_first(llm_on):
    w = llm_on
    w.flow.warmup_disclosure = "DISCLOSURE"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, text_message("Is VAT included?", "wamid.1")) == "answered (sent)"
    payload = last(w.bot)
    assert body_of(payload) == "Prices include 5% VAT.\n\nDISCLOSURE"
    assert [b["reply"]["title"] for b in payload["interactive"]["action"]["buttons"]] == [
        "Choose call time",
        "Not ready yet",
    ]
    assert button_ids(payload) == ["waq:go:@call", "waq:go:notready"]
    warmup.process(dialogue.id, text_message("And the service charge?", "wamid.2"))
    assert body_of(last(w.bot)) == "Prices include 5% VAT."
    dialogue.refresh_from_db()
    assert dialogue.llm_answers == 2 and dialogue.disclosed_at
    assert w.model.seen[0]["facts"] == "FACTS: test facts"


def test_the_model_never_sees_the_number_or_the_name(llm_on, django_capture_on_commit_callbacks):
    w = llm_on
    dialogue = dialogue_for(w.flow)
    lead = dialogue.lead
    with django_capture_on_commit_callbacks(execute=True):
        warmup.process(dialogue.id, text_message(f"I am Test Person, call me on {CUSTOMER}", "wamid.1"))
    prompt = w.model.seen[0]["prompt"]
    assert CUSTOMER not in prompt and CUSTOMER.lstrip("+") not in prompt
    assert "Test Person" not in prompt and lead.name not in prompt
    assert "[number]" in prompt and "[name]" in prompt


@pytest.mark.parametrize(
    "answer, node, state_after",
    [
        ({"action": "call"}, "call_fallback", WaqDialogue.STATE_ACTIVE),
        ({"action": "updates"}, "holding", WaqDialogue.STATE_ACTIVE),  # no such action any more: a person
        ({"action": "stop"}, "stop_done", WaqDialogue.STATE_STOPPED),
        ({"action": "human"}, "human_done", WaqDialogue.STATE_HUMAN),
        ({"action": "bot"}, "bot", WaqDialogue.STATE_ACTIVE),
        ({"action": "unsure"}, "holding", WaqDialogue.STATE_ACTIVE),
    ],
)
def test_llm_actions(llm_on, answer, node, state_after):
    w = llm_on
    w.model.answer = answer
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("something", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, node)
    assert state(dialogue) == state_after


def test_llm_book_takes_the_customers_time(llm_on):
    w = llm_on
    w.model.answer = {"action": "book", "when": "Thursday 3pm"}
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("Thursday at 3pm works", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Thursday 3pm")
    assert state(dialogue) == WaqDialogue.STATE_BOOKED


@pytest.mark.parametrize(
    "text, reason",
    [
        ("Returns are guaranteed.", "banned word"),
        ("See https://example.com/x", "link"),
        ("See www.example.com", "link"),
        ("Call +44 20 7946 0000", "phone number"),
        ("x" * 1100, "chars"),
    ],
)
def test_refused_llm_answers_go_to_holding(llm_on, text, reason):
    w = llm_on
    w.model.answer = {"action": "answer", "text": text}
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("question", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    event = WaqEvent.objects.get(kind=WaqEvent.KIND_LLM_ERROR)
    assert reason in event.data["error"]
    assert any(kind == notify.KIND_QUESTION for _, kind, _t in w.notified)


def test_site_links_and_prices_pass_the_check(llm_on):
    flow = llm_on.flow
    assert agent.check_answer("From $169,983 (OMR 65,378), see https://muriya.photon.estate/jebel-sifah", flow) == ""
    assert agent.check_answer("10% down, 12 quarterly instalments of 7.5% (2,000+ homes).", flow) == ""


def test_llm_unavailable_holds_and_alerts(llm_on):
    w = llm_on
    w.model.answer = agent.AgentUnavailable("down", kind="timeout")
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("question", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert WaqEvent.objects.get(kind=WaqEvent.KIND_LLM_ERROR).data["error_kind"] == "timeout"
    assert any("LLM unavailable" in alert for alert in w.bot.alerts)


def test_llm_off_holds_once_and_always_notifies(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("first question", "wamid.1"))
    warmup.process(dialogue.id, text_message("second question", "wamid.2"))
    assert [body_of(p) for p in payloads(w.bot)] == [node_text(w.flow, "holding")]
    questions = [text for _, kind, text in w.notified if kind == notify.KIND_QUESTION]
    assert len(questions) == 2 and "second question" in questions[1]


@pytest.mark.parametrize("question", ["Are you a bot?", "is this AI", "Am I talking to a real person?", "ты бот?"])
def test_bot_question_without_the_llm_gets_the_honest_node(w, question):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message(question, "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "bot")


def test_agent_reply_parses_structured_output(settings, monkeypatch):
    """The real agent.reply with a fake SDK client: request shape and parsing."""
    import anthropic

    settings.ANTHROPIC_API_KEY = "test-key"
    captured = {}

    class Block:
        type = "text"
        text = json.dumps({"action": "answer", "text": "Hi", "when": "", "reason": "facts"})

    class Response:
        stop_reason = "end_turn"
        content = [Block()]

    class Messages:
        def create(self, **kwargs):
            captured.update(kwargs)
            return Response()

    class Client:
        def __init__(self, **kwargs):
            captured["client"] = kwargs
            self.messages = Messages()

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    lead = WaqLead(phone=CUSTOMER, name="Test Person")
    result = agent.reply("FACTS", [("customer", "hello")], "question", lead)
    assert result == {"action": "answer", "text": "Hi", "when": "", "reason": "facts"}
    assert captured["client"]["max_retries"] == 1 and captured["client"]["timeout"] == agent.REQUEST_TIMEOUT_SECONDS
    assert captured["output_config"]["format"]["schema"] == agent.OUTPUT_SCHEMA
    assert "never claim to be a human" in captured["system"].lower()
    with pytest.raises(agent.AgentUnavailable):
        agent.reply("", [], "q", lead)


def test_agent_retries_a_schema_failure_and_reads_the_last_text_block(settings, monkeypatch):
    import anthropic
    from types import SimpleNamespace

    settings.ANTHROPIC_API_KEY = "test-key"

    def answer(stop_reason, *texts):
        return SimpleNamespace(stop_reason=stop_reason, content=[SimpleNamespace(type="text", text=t) for t in texts])

    good = json.dumps({"action": "answer", "text": "Hi", "when": "", "reason": "facts"})
    bad = json.dumps({"action": "stop", "text": "", "when": "", "reason": ""})
    queue = []

    class Client:
        def __init__(self, **kwargs):
            self.messages = self

        def create(self, **kwargs):
            return queue.pop(0)

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    lead = WaqLead(phone=CUSTOMER, name="Test Person")
    queue[:] = [answer("schema_enforcement_failed", bad), answer("end_turn", '{"action": "st', good)]
    assert agent.reply("FACTS", [], "question", lead)["action"] == "answer"
    assert queue == []

    queue[:] = [answer("schema_enforcement_failed", bad)] * 10
    with pytest.raises(agent.AgentUnavailable) as caught:
        agent.reply("FACTS", [], "question", lead)
    assert caught.value.kind == "schema_enforcement_failed"
    assert len(queue) == 10 - (classify.SCHEMA_RETRIES + 1)


def test_agent_has_no_updates_action_and_refuses_it(settings, monkeypatch):
    """The subscription is gone: the model is not offered "updates", and an
    answer with it is refused like any unknown action (holding + alert)."""
    import anthropic

    settings.ANTHROPIC_API_KEY = "test-key"
    assert "updates" not in agent.ACTIONS
    assert "updates" not in agent.OUTPUT_SCHEMA["properties"]["action"]["enum"]
    assert "- updates:" not in agent.SYSTEM_PROMPT
    # "Later / not ready" must not land in the stop list: the prompt sends it to unsure.
    assert '"send news later" is NOT stop: use unsure.' in agent.SYSTEM_PROMPT

    class Block:
        type = "text"
        text = json.dumps({"action": "updates", "text": "", "when": "", "reason": "later"})

    class Response:
        stop_reason = "end_turn"
        content = [Block()]

    class Client:
        def __init__(self, **kwargs):
            self.messages = self

        def create(self, **kwargs):
            return Response()

    monkeypatch.setattr(anthropic, "Anthropic", Client)
    with pytest.raises(agent.AgentUnavailable) as caught:
        agent.reply("FACTS", [], "send me news later", WaqLead(phone=CUSTOMER, name="Test Person"))
    assert caught.value.kind == "bad_answer"


# ---------------------------------------------------------------------- nudge


class FakeClock:
    """warmup's `timezone` with a fixed now() (everything else is Django's):
    the nudge depends on the customer's local hour, so its tests run at a
    chosen moment, not at the moment the suite happens to run."""

    def __init__(self, moment):
        self.moment = moment

    def now(self):
        return self.moment

    def __getattr__(self, name):
        return getattr(timezone, name)


@pytest.fixture()
def clock(monkeypatch):
    fake = FakeClock(timezone.now())
    monkeypatch.setattr(warmup, "timezone", fake)
    return fake


LONDON = "Europe/London"


def london(*args):
    """An aware datetime, local London time (2026-01-14 = winter, GMT)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime(*args, tzinfo=ZoneInfo(LONDON))


def in_london(**fields):
    return {"payload": {**SALALAH_VILLA, "client_timezone": LONDON}, **fields}


def test_nudge_once_at_its_daytime_moment_and_only_to_the_silent(w, clock):
    """Defaults 240 / 1380 min, day 10-20 local. At 19:50 London: silent since
    09:00 -> due (moment 20:00); since 12:00 -> not yet (11:00 tomorrow);
    since 20:00 yesterday -> missed (moment 19:00 today, never later); since
    09:00 but answered -> never."""
    clock.moment = london(2026, 1, 14, 19, 50)
    due = dialogue_for(w.flow, **in_london(last_inbound_at=london(2026, 1, 14, 9, 0)))
    early = dialogue_for(w.flow, phone="+15550100003", **in_london(last_inbound_at=london(2026, 1, 14, 12, 0)))
    late = dialogue_for(w.flow, phone="+15550100004", **in_london(last_inbound_at=london(2026, 1, 13, 20, 0)))
    wrote = dialogue_for(
        w.flow, phone="+15550100005", **in_london(last_inbound_at=london(2026, 1, 14, 9, 0), inbound_count=1)
    )
    assert warmup.run_schedule() == {"nudged": 1, "closed": 0}
    assert [p["to"] for p in payloads(w.bot)] == [CUSTOMER.lstrip("+")]
    assert body_of(last(w.bot)) == node_text(w.flow, "nudge")
    assert button_ids(last(w.bot)) == ["waq:go:@call", "waq:go:@stop"]
    assert warmup.run_schedule()["nudged"] == 0
    assert len(payloads(w.bot)) == 1
    for dialogue in (early, late, wrote):
        dialogue.refresh_from_db()
        assert dialogue.nudge_sent_at is None
    due.refresh_from_db()
    assert due.nudge_sent_at is not None


def test_nudge_with_two_buttons_is_valid_and_its_taps_work(w, clock):
    """nudge = @call and @stop (no subscription, no guide node)."""
    assert scenario.validate(w.flow.warmup_script) == []
    nodes = scenario.nodes(w.flow.warmup_script)
    assert "guide" not in nodes
    assert [b["go"] for b in nodes["nudge"]["buttons"]] == [scenario.ACTION_CALL, scenario.ACTION_STOP]
    clock.moment = london(2026, 1, 14, 19, 50)
    dialogue = dialogue_for(w.flow, **in_london(last_inbound_at=london(2026, 1, 14, 9, 0)))
    assert warmup.run_schedule()["nudged"] == 1
    assert body_of(last(w.bot)) == node_text(w.flow, "nudge")
    assert button_ids(last(w.bot)) == ["waq:go:@call", "waq:go:@stop"]
    assert warmup.process(dialogue.id, tap("waq:go:@call", message_id="wamid.G")) == warmup.SENT
    dialogue.refresh_from_db()
    assert dialogue.last_node == "call_fallback"  # @call: the call node (no form here: its fallback)
    assert warmup.process(dialogue.id, tap("waq:go:@stop", message_id="wamid.S")) == "stopped (sent)"
    assert state(dialogue) == WaqDialogue.STATE_STOPPED


def test_failed_nudge_is_never_repeated(w, clock):
    w.bot.graph.error = "boom"
    clock.moment = london(2026, 1, 14, 19, 45)
    dialogue_for(w.flow, **in_london(last_inbound_at=london(2026, 1, 14, 9, 0)))
    warmup.run_schedule()
    clock.moment = london(2026, 1, 14, 19, 50)
    warmup.run_schedule()
    assert len(w.bot.graph.calls) == 1


def test_old_dialogues_are_closed(w):
    old = dialogue_for(w.flow, started_at=timezone.now() - timedelta(days=8))
    young = dialogue_for(w.flow, phone=CUSTOMER_2, started_at=timezone.now() - timedelta(days=6))
    tasks.run_schedule()
    assert state(old) == WaqDialogue.STATE_CLOSED and state(young) == WaqDialogue.STATE_ACTIVE


# ----------------------------------------------------------------------- hooks


def inbound_value(message):
    return {"messages": [{"from": CUSTOMER.lstrip("+"), "timestamp": str(int(timezone.now().timestamp())), **message}]}


def test_hook_routes_an_unmatched_message_to_the_dialogue(w):
    dialogue = dialogue_for(w.flow)
    value = inbound_value({"id": "wamid.H1", "type": "interactive",
                           "interactive": {"type": "button_reply", "button_reply": {"id": "waq:go:why", "title": "Why"}}})
    assert hooks.handle_inbound_value(value, w.bot.cfg.phone) == ["dialogue"]
    name, kwargs = w.queued[-1]
    assert name == "process_dialogue"
    assert kwargs["args"][0] == dialogue.id and kwargs["args"][1]["payload"] == "waq:go:why"
    assert kwargs["argsrepr"] == "(redacted)"


def test_hook_new_lead_waiting_on_a_template_wins(w, monkeypatch):
    replies = []
    monkeypatch.setattr(tasks.process_reply, "apply_async", lambda *a, **kw: replies.append(kw))
    dialogue_for(w.flow)
    waiting_lead(phone=CUSTOMER)
    assert hooks.handle_inbound_value(inbound_value({"id": "wamid.H2", "type": "text", "text": {"body": "hi"}}),
                                      w.bot.cfg.phone) == ["queued"]
    assert len(replies) == 1 and not [q for q in w.queued if q[0] == "process_dialogue"]


def test_hook_prefers_the_dialogue_whose_message_was_quoted(w):
    older = dialogue_for(w.flow, started_at=timezone.now() - timedelta(days=2))
    newer = dialogue_for(w.flow, started_at=timezone.now() - timedelta(hours=1))
    WaqMessage.objects.create(lead=older.lead, direction="out", kind=WaqMessage.KIND_DIALOGUE, wamid="wamid.OUT-OLD")
    value = inbound_value({"id": "wamid.H3", "type": "text", "text": {"body": "hi"}, "context": {"id": "wamid.OUT-OLD"}})
    hooks.handle_inbound_value(value, w.bot.cfg.phone)
    assert w.queued[-1][1]["args"][0] == older.id
    hooks.handle_inbound_value(inbound_value({"id": "wamid.H4", "type": "text", "text": {"body": "hi"}}), w.bot.cfg.phone)
    assert w.queued[-1][1]["args"][0] == newer.id


def test_hook_repeated_yes_on_the_template_reaches_the_dialogue(w):
    dialogue = dialogue_for(w.flow)
    WaqLead.objects.filter(pk=dialogue.lead_id).update(confirmation_wamid="wamid.TPL")
    value = inbound_value({"id": "wamid.H5", "type": "button", "button": {"payload": "waq:yes", "text": "Yes"},
                           "context": {"id": "wamid.TPL"}})
    assert hooks.handle_inbound_value(value, w.bot.cfg.phone) == ["dialogue"]


@pytest.mark.parametrize(
    "fields",
    [
        {"state": WaqDialogue.STATE_BOOKED},
        {"state": WaqDialogue.STATE_OPERATOR},
        {"started_at": timezone.now() - timedelta(days=8)},
    ],
)
def test_hook_skips_closed_and_old_dialogues(w, fields):
    dialogue_for(w.flow, **fields)
    assert hooks.handle_inbound_value(inbound_value({"id": "wamid.H6", "type": "text", "text": {"body": "x"}}),
                                      w.bot.cfg.phone) == ["not ours"]


def test_hook_skips_a_flow_with_warmup_off(w):
    dialogue_for(w.flow)
    type(w.flow).objects.filter(pk=w.flow.pk).update(warmup_enabled=False)
    assert hooks.handle_inbound_value(inbound_value({"id": "wamid.H7", "type": "text", "text": {"body": "x"}}),
                                      w.bot.cfg.phone) == ["not ours"]


def test_hook_never_raises(w, monkeypatch):
    dialogue_for(w.flow)

    def boom(*a, **kw):
        raise RuntimeError("broker down")

    monkeypatch.setattr(tasks.process_dialogue, "apply_async", boom)
    assert hooks.handle_inbound_value(inbound_value({"id": "wamid.H8", "type": "text", "text": {"body": "x"}}),
                                      w.bot.cfg.phone) == ["error"]


def test_slim_message_reads_a_form_answer():
    response = {"flow_token": "waq:5", "date": "2026-12-11"}
    message = {"id": "wamid.F", "type": "interactive", "timestamp": "1",
               "interactive": {"type": "nfm_reply", "nfm_reply": {"response_json": json.dumps(response), "body": "Sent"}}}
    slim = hooks.slim_message(message)
    assert slim["payload"] == "waq:form" and slim["form"] == response and slim["text"] == hooks.FORM_TEXT
    message["interactive"]["nfm_reply"]["response_json"] = "{bad"
    assert hooks.slim_message(message)["form"] == {}


# -------------------------------------------------------------------- operator


def test_operator_message_takes_over(w):
    dialogue = dialogue_for(w.flow)
    assert hooks.handle_operator_message(chat=CUSTOMER.lstrip("+"), bitrix_user_id="12", has_content=True) == "operator"
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_OPERATOR and dialogue.operator_at
    assert WaqEvent.objects.get(kind=WaqEvent.KIND_OPERATOR).data["bitrix_user_id"] == "12"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bitrix_user_id": "77", "has_content": True},  # a robot from the ignore list
        {"bitrix_user_id": "12", "has_content": False},  # empty
        {"bitrix_user_id": "12", "has_content": True, "command": "#WA_UNBLOCK"},
        {"bitrix_user_id": "", "has_content": True},  # the line's own automatic message
        {"bitrix_user_id": "0", "has_content": True},
        {"bitrix_user_id": None, "has_content": True},
    ],
)
def test_not_a_takeover(w, kwargs):
    w.flow.warmup_operator_ignore_ids = "5, 77"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    hooks.handle_operator_message(chat=CUSTOMER, **kwargs)
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE


def test_operator_hook_never_raises_and_ignores_unknown_numbers(w, monkeypatch):
    assert hooks.handle_operator_message(chat="", bitrix_user_id="1") == "no phone"
    assert hooks.handle_operator_message(chat="15559999999", bitrix_user_id="1") == "no dialogue"
    monkeypatch.setattr(WaqDialogue.objects, "filter", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id="1") == "error"


def test_operator_worker_side(w):
    dialogue = dialogue_for(w.flow)
    assert warmup.operator_takeover([dialogue.id]) == 1
    assert state(dialogue) == WaqDialogue.STATE_OPERATOR


def test_open_line_lines_of_the_bot_go_as_the_customer_side(w):
    """The bot's lines reach the open line through imconnector.send.messages
    (bitrix tasks.send_messages), never as an operator message: they cannot
    trigger ONIMCONNECTORMESSAGEADD and the takeover."""
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:why"))
    entry = w.bot.open_line[-1]
    assert entry["kwargs"] == {"manager_id": 0}
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE


# ------------------------------------------------------------ journal, transcript


def test_journal_and_transcript_show_the_dialogue(w, django_capture_on_commit_callbacks):
    dialogue = dialogue_for(w.flow)
    with django_capture_on_commit_callbacks(execute=True):
        warmup.process(dialogue.id, tap("waq:go:why", "Why Oman & rentals", "wamid.J1"))
    rows = list(WaqMessage.objects.filter(lead=dialogue.lead).order_by("id"))
    assert [(r.direction, r.kind, r.msg_type) for r in rows] == [
        ("in", WaqMessage.KIND_INBOUND, "interactive"),
        ("out", WaqMessage.KIND_DIALOGUE, "interactive"),
    ]
    assert rows[1].text.endswith("[Payment & buying] [Choose call time] [Not ready yet]")
    text = transcript.render(rows)
    assert "Бот → клиенту, прогрев" in text and "Клиент, кнопка\nWhy Oman & rentals" in text


def test_record_dialogue_never_raises():
    journal.record_dialogue(None, "x", "wamid.none", "text")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Hello, I am the manager", {"has_content": True, "command": ""}),
        ("#wa_block", {"has_content": True, "command": "#wa_block"}),
    ],
)
def test_bitrix_operator_event_calls_the_hook(w, monkeypatch, text, expected):
    """separator/bitrix/utils.py, ONIMCONNECTORMESSAGEADD on a waba connector:
    the waq hook gets the customer's number, the Bitrix user and the content."""
    from separator.bitrix import utils as bitrix_utils
    from separator.bitrix.models import AppInstance

    line = w.bot.cfg.phone.line
    appinstance = AppInstance.objects.create(portal=line.portal, auth_status="L", application_token="test-token-1")
    calls = []
    monkeypatch.setattr(bitrix_utils.waq_hooks, "handle_operator_message", lambda **kw: calls.append(kw))
    monkeypatch.setattr(bitrix_utils.attribution_hooks, "handle_outbound_bitrix_message", lambda **kw: None)
    monkeypatch.setattr(bitrix_utils.attribution_hooks, "handle_outbound_sent", lambda **kw: None)
    monkeypatch.setattr(bitrix_utils.waba, "send_message_from_phone", lambda phone, message: {"messages": [{"id": "w"}]})
    monkeypatch.setattr(bitrix_utils, "send_delivery_status", lambda *a, **kw: None)
    monkeypatch.setattr(bitrix_utils, "parse_block_command", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(bitrix_utils, "handle_waba_send_error", lambda *a, **kw: False)
    data = {
        "event": "ONIMCONNECTORMESSAGEADD",
        "auth[user_id]": "12",
        "auth[application_token]": "test-token-1",
        "data[CONNECTOR]": line.connector.code,
        "data[LINE]": line.line_id,
        "data[MESSAGES][0][im][message_id]": "501",
        "data[MESSAGES][0][im][chat_id]": "601",
        "data[MESSAGES][0][chat][id]": CUSTOMER.lstrip("+"),
        "data[MESSAGES][0][message][text]": text,
    }
    bitrix_utils.event_processor.run(data)
    assert calls == [{"chat": CUSTOMER.lstrip("+"), "bitrix_user_id": "12", **expected}]


# ----------------------------------------------------------------------- media


def webp_bytes():
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", (4, 3), (10, 20, 30, 128)).save(out, format="WEBP")
    return out.getvalue()


class FakeDownload:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_content(self, size):
        for start in range(0, len(self.data), size):
            yield self.data[start:start + size]


def test_media_converts_webp_to_jpeg_uploads_once_and_caches(bot, monkeypatch):
    from separator.waba import utils as waba_utils
    from separator.waq import media
    from separator.waq.models import WaqMediaCache

    downloads, uploads = [], []
    monkeypatch.setattr(media.requests, "get", lambda url, **kw: downloads.append((url, kw)) or FakeDownload(webp_bytes()))

    def fake_call_api(waba=None, endpoint=None, method="get", files=None, data=None, **kw):
        uploads.append({"endpoint": endpoint, "files": files, "data": data})
        return {"id": "media-77"}

    monkeypatch.setattr(waba_utils, "call_api", fake_call_api)
    phone = bot.cfg.phone
    url = "https://muriya.photon.estate/muriya-assets/salalah/plan-10.webp"
    assert media.jpeg_media_id(phone, url) == "media-77"
    assert media.jpeg_media_id(phone, url) == "media-77"
    assert len(downloads) == 1 and downloads[0][1]["timeout"] == 10
    assert len(uploads) == 1
    name, content, mime = uploads[0]["files"]["file"]
    assert uploads[0]["endpoint"] == "test-phone-id-1/media" and mime == "image/jpeg" and name == "plan-10.jpg"
    assert content[:3] == b"\xff\xd8\xff"  # JPEG
    assert uploads[0]["data"]["messaging_product"] == "whatsapp"
    assert WaqMediaCache.objects.get().media_id == "media-77"
    # Older than 25 days: uploaded again.
    WaqMediaCache.objects.update(uploaded_at=timezone.now() - timedelta(days=26))
    media.jpeg_media_id(phone, url)
    assert len(uploads) == 2


@pytest.mark.parametrize("failure", ["status", "too_big", "not_an_image", "upload"])
def test_media_failures_give_no_image(bot, monkeypatch, failure):
    from separator.waba import utils as waba_utils
    from separator.waq import media

    data = {"status": webp_bytes(), "too_big": b"x" * (media.MAX_BYTES + 1), "not_an_image": b"nope",
            "upload": webp_bytes()}[failure]
    monkeypatch.setattr(media.requests, "get",
                        lambda url, **kw: FakeDownload(data, 404 if failure == "status" else 200))

    def fake_call_api(**kw):
        raise Exception({"error": "bad"})

    monkeypatch.setattr(waba_utils, "call_api", fake_call_api)
    assert media.jpeg_media_id(bot.cfg.phone, "https://example.test/a.webp") is None


def test_media_download_through_the_real_requests_is_blocked_and_caught(bot):
    from separator.waq import media

    assert media.jpeg_media_id(bot.cfg.phone, "https://example.test/a.webp") is None



# ------------------------------------------------------------ review round 1


def test_operator_takeover_is_traced_while_the_flow_traces(w, monkeypatch, django_capture_on_commit_callbacks):
    lines = []
    monkeypatch.setattr(tasks.deliver_trace, "apply_async", lambda *a, **kw: lines.append(kw["args"]))
    w.flow.trace_until = timezone.now() + timedelta(days=1)
    w.flow.notify_telegram = True
    w.flow.notify_telegram_chat_id = "-100123"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    with django_capture_on_commit_callbacks(execute=True):
        assert hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id="12") == "operator"
    assert lines == [[dialogue.lead_id, "оператор 12 написал клиенту — бот в этом диалоге замолчал"]]


def test_wa_block_stops_the_dialogue_without_a_message(w):
    dialogue = dialogue_for(w.flow)
    assert hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id="12", command="#wa_block") == "blocked"
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_STOPPED and dialogue.stopped_at
    assert WaqEvent.objects.get(kind=WaqEvent.KIND_OPERATOR).data["state"] == "stopped"
    assert warmup.bridge(dialogue.id) == warmup.BLOCKED
    assert payloads(w.bot) == []


def test_operator_message_before_the_dialogue_stops_its_start(w):
    """The operator wrote right after "Yes", before the dialogue existed (the
    hook found nothing to end): the start sends nothing."""
    assert hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id="12") == "no dialogue"
    dialogue = dialogue_for(w.flow, started_at=timezone.now() - timedelta(minutes=1))
    assert warmup.start(dialogue.id) == "operator"
    assert payloads(w.bot) == []
    assert state(dialogue) == WaqDialogue.STATE_OPERATOR
    assert warmup.COMMENT_OPERATOR_FIRST in comments_of(w.bot)


@pytest.mark.parametrize("case", ["before_yes", "ignored_user", "no_user"])
def test_operator_messages_that_do_not_stop_the_start(w, case):
    w.flow.warmup_operator_ignore_ids = "77"
    w.flow.save()
    user = {"before_yes": "12", "ignored_user": "77", "no_user": ""}[case]
    hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id=user)
    started = timezone.now() + timedelta(seconds=1) if case == "before_yes" else timezone.now() - timedelta(minutes=1)
    dialogue = dialogue_for(w.flow, started_at=started)
    assert warmup.start(dialogue.id) == "started"


def test_operator_cache_error_is_silent(w, monkeypatch):
    from django.core.cache import cache

    monkeypatch.setattr(cache, "set", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("cache down")))
    monkeypatch.setattr(cache, "get", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("cache down")))
    assert hooks.handle_operator_message(chat=CUSTOMER, bitrix_user_id="12") == "no dialogue"
    dialogue = dialogue_for(w.flow)
    assert warmup.start(dialogue.id) == "started"


def test_question_right_after_yes_reaches_the_dialogue(w, llm):
    """The hook queued both messages while the lead still waited; when the
    question is processed the lead is qualified: it goes to the dialogue
    (before the start ran), so the silent-only bridge and nudge never go."""
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow, payload=dict(SALALAH_VILLA))
    yes = {"id": "wamid.Y", "type": "button", "text": "x", "payload": "waq:yes", "timestamp": str(int(timezone.now().timestamp()))}
    assert tasks.process_reply(lead.id, yes) == "qualified"
    result = tasks.process_reply(lead.id, text_message("Can I pay in euros?", "wamid.Q"))
    assert result == "holding (sent)"
    dialogue = WaqDialogue.objects.get(lead=lead)
    assert dialogue.inbound_count == 1
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert llm.seen == []  # never classified as a template reply
    # The start comes after: carousel yes, bridge no; no nudge either.
    warmup.start(dialogue.id)
    assert last(w.bot)["interactive"]["type"] == "carousel"
    assert warmup.bridge(dialogue.id) == warmup.BLOCKED
    # By time the nudge would be due right now (day 0-24: the moment is latest,
    # 10 minutes ahead), but the customer wrote: none.
    WaqFlow.objects.filter(pk=w.flow.pk).update(warmup_nudge_day_from_hour=0, warmup_nudge_day_to_hour=24)
    WaqDialogue.objects.filter(pk=dialogue.pk).update(last_inbound_at=timezone.now() - timedelta(minutes=1370))
    count = len(payloads(w.bot))
    tasks.run_schedule()
    assert len(payloads(w.bot)) == count
    # The same message again: a duplicate for the dialogue.
    assert tasks.process_reply(lead.id, text_message("Can I pay in euros?", "wamid.Q")) == "duplicate"


def test_lead_closed_between_the_checks_hands_over_without_a_second_journal_row(w, monkeypatch):
    dialogue = dialogue_for(w.flow)
    lead = WaqLead.objects.get(pk=dialogue.lead_id)
    answers = iter([True, False])
    monkeypatch.setattr(WaqLead, "accepts_reply", lambda self, at: next(answers, False))
    recorded = []
    monkeypatch.setattr(journal, "record_inbound", lambda lead, message: recorded.append(message["id"]))
    monkeypatch.setattr(classify, "classify_text", lambda text, project: classify.QUAL_QUESTION)
    assert tasks.process_reply(lead.id, text_message("Is VAT included?", "wamid.R")).startswith("holding")
    assert recorded == ["wamid.R"]
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_DIALOGUE_IN).count() == 1


def test_not_waiting_without_a_dialogue_stays_not_waiting(w):
    lead = make_flow_lead(w.flow, state=WaqLead.STATE_QUALIFIED)
    assert tasks.process_reply(lead.id, text_message("hello", "wamid.X")) == "not waiting"
    assert payloads(w.bot) == []


def test_form_answer_without_a_dialogue_is_never_classified(w, llm):
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow)
    message = {"id": "wamid.FO", "type": "interactive", "text": hooks.FORM_TEXT, "payload": "waq:form",
               "form": {"day": "2026-12-11"}}
    assert tasks.process_reply(lead.id, message) == "ignored"
    assert llm.seen == []
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert payloads(w.bot) == []  # no clarifying question either
    assert comments_of(w.bot) == ["AI: ответ формы вне прогрева"]
    assert not WaqDialogue.objects.exists()


def test_fallback_rechecks_the_state_before_the_old_answer(w):
    dialogue = dialogue_for(w.flow, state=WaqDialogue.STATE_OPERATOR)
    assert warmup._fallback(dialogue, WaqLead.objects.get(pk=dialogue.lead_id), "test", None) == "silent"
    assert payloads(w.bot) == [] and comments_of(w.bot) == []


def test_dialogue_window_counts_from_metas_time_of_yes(w):
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow, payload=dict(SALALAH_VILLA))
    sent = timezone.now() - timedelta(minutes=30)
    tasks.process_reply(lead.id, {"id": "wamid.Y", "type": "button", "payload": "waq:yes", "text": "x",
                                  "timestamp": str(int(sent.timestamp()))})
    dialogue = WaqDialogue.objects.get(lead=lead)
    assert abs((dialogue.last_inbound_at - sent).total_seconds()) < 2
    assert dialogue.started_at == dialogue.last_inbound_at


def test_old_code_can_still_insert_a_flow(db):
    """db_default: an INSERT that knows nothing of the warmup columns works."""
    from django.db import connection

    from separator.waq.models import WaqFlow

    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO waq_waqflow (campaign_id, name, enabled, responsible_user_id, qualified_stage_id, "
            "project_fallback, reply_qual, reply_qual_question, reply_bot, reply_not_me, reply_stop, reply_who, "
            "reply_company, reply_clarify, test_phones, notify_bitrix_user_id, notify_telegram, "
            "notify_telegram_chat_id, trace_until) VALUES ('90000000077', '', false, NULL, '', '', '', '', '', '', "
            "'', '', '', '', '', NULL, false, '', NULL)"
        )
    flow = WaqFlow.objects.get(campaign_id="90000000077")
    assert flow.warmup_enabled is False and flow.warmup_script == {} and flow.warmup_dialogue_days == 7
    assert flow.warmup_call_flow_mode == "published" and flow.warmup_nudge_after_min == 240
    assert flow.warmup_nudge_before_min == 1380
    assert (flow.warmup_nudge_day_from_hour, flow.warmup_nudge_day_to_hour) == (10, 20)


# ------------------------------------------------------------ review round 2


def test_redelivered_qualifying_question_is_answered_once(w, llm, django_capture_on_commit_callbacks):
    """Meta delivers "Yes, how much..." twice; both copies were queued while the
    lead still waited. The first qualifies (the start answers the question),
    the second must change nothing: one answer, one journal row."""
    llm.label = classify.QUAL_QUESTION
    lead = waiting_lead(campaign_id=w.flow.campaign_id, flow=w.flow, payload=dict(SALALAH_VILLA))
    question = text_message("Yes, how much is the 4-bedroom villa?", "wamid.DUP")
    with django_capture_on_commit_callbacks(execute=True):
        assert tasks.process_reply(lead.id, question) == "qualified"
        dialogue = WaqDialogue.objects.get(lead=lead)
        warmup.start(dialogue.id, w.queued[0][1]["args"][1])
        answers = len(payloads(w.bot))
        assert tasks.process_reply(lead.id, question) == "duplicate"
        # The hook's way (a re-delivery after the commit): the same.
        assert warmup.process(dialogue.id, question) == "duplicate"
    assert len(payloads(w.bot)) == answers
    dialogue.refresh_from_db()
    assert dialogue.inbound_count == 0
    assert WaqMessage.objects.filter(lead=lead, direction="in", wamid="wamid.DUP").count() == 1
    assert not WaqEvent.objects.filter(kind=WaqEvent.KIND_DIALOGUE_IN).exists()


def test_redelivered_topic_button_is_answered_once(w, django_capture_on_commit_callbacks):
    dialogue = dialogue_for(w.flow)
    with django_capture_on_commit_callbacks(execute=True):
        assert warmup.process(dialogue.id, tap("waq:go:why", "Why", "wamid.TWICE")) == warmup.SENT
        assert warmup.process(dialogue.id, tap("waq:go:why", "Why", "wamid.TWICE")) == "duplicate"
        assert tasks._hand_to_dialogue(dialogue.lead_id, tap("waq:go:why", "Why", "wamid.TWICE"), True) == "duplicate"
    assert len(payloads(w.bot)) == 1
    assert WaqMessage.objects.filter(direction="in", wamid="wamid.TWICE").count() == 1
    dialogue.refresh_from_db()
    assert dialogue.inbound_count == 1


def test_late_yes_does_not_start_and_tells_a_person(w):
    dialogue = dialogue_for(w.flow, started_at=timezone.now() - timedelta(hours=24),
                            last_inbound_at=timezone.now() - timedelta(hours=24))
    assert warmup.start(dialogue.id) == "late"
    assert payloads(w.bot) == []  # not even reply_qual
    assert state(dialogue) == WaqDialogue.STATE_FALLBACK
    assert warmup.COMMENT_LATE in comments_of(w.bot)
    assert any(warmup.COMMENT_LATE in text for _, kind, text in w.notified if kind == notify.KIND_WARMUP)
    assert w.queued == []


# ------------------------------------- 10.12: a typed day and time, model off


def ask_for_a_time(w, dialogue, how="call"):
    """The customer taps "Choose call time" (@call) or "Book a call" on a card:
    without a form the bot asks to reply with a day and time (call fallback)."""
    if how == "call":
        warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.ASK"))
        assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback")
    else:
        warmup.process(dialogue.id, tap("waq:book:salalah-06~1", "Book a call", "wamid.ASK"))
        assert body_of(last(w.bot)) == node_text(
            w.flow, "card_call_fallback", home_label="Three-bedroom villa, single storey · Lubana Island"
        )
    dialogue.refresh_from_db()
    return dialogue


def booked_updates(w):
    return [data for method, data in w.bot.bitrix if method == "crm.deal.update" and "C1:BOOKED" in str(data)]


def test_typed_time_after_choose_call_time_books_the_call(w):
    dialogue = dialogue_for(w.flow)
    assert ask_for_a_time(w, dialogue).last_node == "call_fallback"
    assert warmup.process(dialogue.id, text_message("Thursday 3pm", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Thursday 3pm")
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_BOOKED and dialogue.booked_at
    assert booking_of(dialogue) == {"slot": "Thursday 3pm", "text": "Thursday 3pm", "home": ""}
    assert booked_updates(w) == [{"id": dialogue.deal_id, "fields": {"STAGE_ID": "C1:BOOKED", "ASSIGNED_BY_ID": 31}}]
    assert ("crm.contact.update", {"id": "501", "fields": {"ASSIGNED_BY_ID": 31}}) in w.bot.bitrix
    zone = warmup.localtime.display_timezone(CUSTOMER).key
    chosen = f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: Thursday 3pm ({zone}) · у клиента сейчас {local_now()}"
    assert chosen in comments_of(w.bot)
    assert [t for _, kind, t in w.notified if kind == notify.KIND_BOOKED] == [
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время не назвал · у клиента сейчас {local_now()}",
        chosen,
    ]
    assert w.flow.warmup_script["openline_notes"]["booked"] in [e["args"][2] for e in w.bot.open_line]
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__step="slot typed").count() == 1
    assert not [n for n in w.notified if n[1] == notify.KIND_QUESTION]
    # The bot is out: a person agrees the time in the same chat.
    assert warmup.process(dialogue.id, text_message("ok thanks", "wamid.C")) == "silent: booked"
    assert len(payloads(w.bot)) == 2


def test_typed_time_after_book_a_call_on_a_card_keeps_the_card(w):
    dialogue = dialogue_for(w.flow)
    assert ask_for_a_time(w, dialogue, how="card").last_node == "card_call_fallback"
    assert warmup.process(dialogue.id, text_message("Friday 11am", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Friday 11am")
    assert booking_of(dialogue) == {"slot": "Friday 11am", "text": "Friday 11am", "home": "Three-bedroom villa, single storey"}
    assert len(booked_updates(w)) == 1
    assert any("дом: Three-bedroom villa, single storey" in c for c in comments_of(w.bot))


@pytest.mark.parametrize("word", ["STOP", " stop ", "Unsubscribe"])
def test_stop_after_the_call_fallback_is_still_a_stop(w, word):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message(word, "wamid.B")) == "stopped (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "stop_done")
    assert state(dialogue) == WaqDialogue.STATE_STOPPED
    assert WaqPhone.objects.get(phone=CUSTOMER).opted_out
    # The deal went to the manager at the @call tap; the stop changes it no more.
    assert len(booked_updates(w)) == 1 and list(dialogue.booking) == ["requested_at"]


@pytest.mark.parametrize("question", ["are you a bot?", "Is this AI? Thursday 3pm", "ты бот?"])
def test_bot_question_after_the_call_fallback_gets_the_bot_node(w, question):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message(question, "wamid.B")) == warmup.SENT
    assert body_of(last(w.bot)) == node_text(w.flow, "bot")
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE
    assert len(booked_updates(w)) == 1  # at the @call tap only


def test_typed_button_title_after_the_call_fallback_stays_the_button(w):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message("tomorrow morning", "wamid.B")) == "booked (sent)"
    assert booking_of(dialogue) == {"slot": "Tomorrow morning", "home": ""}  # the button's title, no typed text
    assert not WaqEvent.objects.filter(data__step="slot typed").exists()
    other = dialogue_for(w.flow, phone="+447700900111")
    ask_for_a_time(w, other)
    assert warmup.process(other.id, text_message("Not ready yet", "wamid.N")) == warmup.SENT
    assert body_of(last(w.bot)) == node_text(w.flow, "notready")


def test_redelivered_typed_time_books_once(w, django_capture_on_commit_callbacks):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    message = text_message("Monday 10:30", "wamid.TWICE")
    with django_capture_on_commit_callbacks(execute=True):
        assert warmup.process(dialogue.id, message) == "booked (sent)"
        assert warmup.process(dialogue.id, message) == "duplicate"
        # The reply path: the booked dialogue no longer takes messages.
        assert tasks._hand_to_dialogue(dialogue.lead_id, message, True) is None
        assert tasks.process_reply(dialogue.lead_id, message) in ("duplicate", tasks.NOT_WAITING)
    assert [body_of(p) for p in payloads(w.bot)][1:] == [node_text(w.flow, "booked_slot", slot="Monday 10:30")]
    assert len(booked_updates(w)) == 1
    # The @call tap's and the time's: never a third.
    assert len([t for _, kind, t in w.notified if kind == notify.KIND_BOOKED]) == 2
    assert WaqMessage.objects.filter(direction="in", wamid="wamid.TWICE").count() == 1
    dialogue.refresh_from_db()
    assert dialogue.inbound_count == 2


@pytest.mark.parametrize("text", ["What is the payment plan?", "Is it ready by March?", "Not now", "ok"])
def test_text_that_is_not_a_day_or_time_still_goes_to_holding(w, text):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message(text, "wamid.B")) == "holding (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE
    assert [t for _, kind, t in w.notified if kind == notify.KIND_QUESTION][0].endswith(text)
    assert WaqEvent.objects.filter(data__step="typed after the call node: not a day or time").count() == 1
    # The deal went to the manager at the @call tap; holding changes nothing there.
    assert len(booked_updates(w)) == 1
    assert [t for _, kind, t in w.notified if kind == notify.KIND_BOOKED] == [
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время не назвал · у клиента сейчас {local_now()}"
    ]


def test_a_time_is_read_only_right_after_the_call_fallback(w):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    warmup.process(dialogue.id, tap("waq:go:why", "Why", "wamid.W"))  # another node in between
    dialogue.refresh_from_db()
    assert dialogue.last_node == "why"
    assert warmup.process(dialogue.id, text_message("Thursday 3pm", "wamid.B")) == "holding (sent)"
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE
    # Never asked: the same.
    fresh = dialogue_for(w.flow, phone=CUSTOMER_2)
    assert warmup.process(fresh.id, text_message("Thursday 3pm", "wamid.F")) == "holding (sent)"


def test_after_the_carousel_the_last_node_is_empty(w):
    dialogue = dialogue_for(w.flow)
    WaqDialogue.objects.filter(pk=dialogue.pk).update(last_node="call_fallback")
    assert warmup.start(dialogue.id) == "started"
    dialogue.refresh_from_db()
    assert dialogue.last_node == ""


def test_with_the_model_on_the_typed_time_goes_to_the_model(llm_on):
    w = llm_on
    w.model.answer = {"action": "unsure"}
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message("Thursday 3pm", "wamid.B")) == "holding (sent)"
    assert w.model.seen[0]["question"] == "Thursday 3pm"
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE


def test_after_a_form_message_a_typed_time_is_not_read(w):
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = "CHOOSE_TIME"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.ASK"))
    dialogue.refresh_from_db()
    assert dialogue.last_node == "call"
    assert warmup.process(dialogue.id, text_message("Thursday 3pm", "wamid.B")) == "holding (sent)"


def test_typed_slot_is_cleaned_for_the_bold_answer(w):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    warmup.process(dialogue.id, text_message("*Monday* 10:30\n\nor _Tuesday_ ~morning~!", "wamid.B"))
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Monday 10:30 or Tuesday morning")
    dialogue.refresh_from_db()
    assert dialogue.booking["slot"] == "Monday 10:30 or Tuesday morning"
    assert dialogue.booking["text"] == "*Monday* 10:30\n\nor _Tuesday_ ~morning~!"
    # People see the customer's own words next to the cleaned slot.
    assert any("клиент написал: «*Monday* 10:30 or _Tuesday_ ~morning~!»" in c for c in comments_of(w.bot))


def test_long_typed_slot_is_cut_at_a_word(w):
    said = (
        "Any time on Friday works for me, but I'd prefer the afternoon because of work - "
        "and please call on WhatsApp, not Zoom"
    )
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message(said, "wamid.B")) == "booked (sent)"
    dialogue.refresh_from_db()
    slot = dialogue.booking["slot"]
    assert len(slot) <= warmup.SLOT_MAX and slot.endswith("…") and said.startswith(slot[:-1])
    assert slot == "Any time on Friday works for me, but I'd prefer the afternoon because of work…"
    # The customer's words are not repeated back: booked_slot_long.
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot_long")
    assert any(said in c for c in comments_of(w.bot))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Thursday 3pm", "Thursday 3pm"),
        ("  tomorrow after 5 pm UK time. ", "tomorrow after 5 pm UK time"),
        ("Mon 10 a.m.", "Mon 10 a.m."),
        ("- Friday?!", "Friday"),
        ("> 15:00 Dubai", "15:00 Dubai"),
        ("Monday\n10:30", "Monday 10:30"),
        ("```Wednesday```", "Wednesday"),
        ("x" * 100, "x" * 79 + "…"),
    ],
)
def test_clean_slot(text, expected):
    assert warmup.clean_slot(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Thursday 3pm", "tomorrow", "Tue morning", "15:00", "at 5", "after 6 UK time", "10am-12pm", "anytime",
        "next week", "15 Dec", "December 15th", "12/12", "in 2 hours", "завтра в 15", "в четверг после обеда",
        "Can we do Monday?", "Weekend works",
    ],
)
def test_looks_like_time(text):
    assert warmup.looks_like_time(text)


@pytest.mark.parametrize(
    "text",
    [
        "What is the payment plan?", "Is it ready by March?", "Not now", "ok", "Is the 3 bedroom available?",
        "Price 1.25 million?", "from 3 bedrooms", "Send me the brochure", "How much is it?",
        "Can I resell it at any time?", "Will prices change next week?",
    ],
)
def test_not_a_time(text):
    assert not warmup.looks_like_time(text)


def test_slot_ask_nodes():
    script = load("warmup_script.json")
    assert scenario.slot_ask_nodes(script) == {"call_fallback", "card_call_fallback"}
    plain = copy.deepcopy(script)
    for node_id in ("call", "card_call"):
        plain["nodes"][node_id].pop("flow_cta")
        plain["nodes"][node_id].pop("fallback")
    assert scenario.slot_ask_nodes(plain) == {"call", "card_call"}
    assert scenario.validate(plain) == []


def test_node_id_longer_than_last_node_is_refused():
    script = load("warmup_script.json")
    script["nodes"]["n" * 65] = {"text": "x", "buttons": []}
    assert any("node id longer than 64" in e for e in scenario.validate(script))


# ------------------------------- 10.12: the answer node by the typed {slot}


@pytest.mark.parametrize(
    "said, node, slot",
    [
        ("Thursday 3pm", "booked_slot", "Thursday 3pm"),
        ("Thursday 3pm UK time", "booked_slot_own_tz", "Thursday 3pm UK time"),
        ("tomorrow 15:00 GMT+4", "booked_slot_own_tz", "tomorrow 15:00 GMT+4"),
        ("Monday 10am Dubai", "booked_slot_own_tz", "Monday 10am Dubai"),
        ("завтра в 15 по Москве", "booked_slot_own_tz", "завтра в 15 по Москве"),
        ("Monday or Tuesday, any time after 4 pm", "booked_slot", "Monday or Tuesday, any time after 4 pm"),
        ("Monday or Tuesday, anytime after 4 pm please", "booked_slot_long", None),
        # Long and naming a zone: the long answer wins.
        ("Friday afternoon or Saturday morning, London time works best", "booked_slot_long", None),
    ],
)
def test_typed_slot_picks_the_answer_node(w, said, node, slot):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message(said, "wamid.B")) == "booked (sent)"
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_BOOKED
    values = {"slot": slot} if slot else {}
    assert body_of(last(w.bot)) == node_text(w.flow, node, **values)
    assert len(booked_updates(w)) == 1
    assert dialogue.booking["text"] == said


def test_without_the_optional_nodes_every_slot_gets_booked_slot(w):
    for node_id in ("booked_slot_own_tz", "booked_slot_long"):
        w.flow.warmup_script["nodes"].pop(node_id)
    w.flow.save()
    first = dialogue_for(w.flow)
    ask_for_a_time(w, first)
    warmup.process(first.id, text_message("Thursday 3pm UK time", "wamid.B"))
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Thursday 3pm UK time")
    long_one = dialogue_for(w.flow, phone=CUSTOMER_2)
    warmup.process(long_one.id, tap("waq:go:@call", "Choose call time", "wamid.ASK2"))
    warmup.process(long_one.id, text_message("Friday afternoon or Saturday morning, London time works best", "wamid.C"))
    assert body_of(last(w.bot)) == node_text(
        w.flow, "booked_slot", slot="Friday afternoon or Saturday morning, London time works best"
    )


def test_slot_button_and_model_time_use_the_same_choice(w):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    warmup.process(dialogue.id, tap("waq:go:@slot:0", "Tomorrow morning", "wamid.B"))
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Tomorrow morning")


def test_llm_time_naming_a_zone_gets_the_own_tz_node(llm_on):
    w = llm_on
    w.model.answer = {"action": "book", "when": "Thursday 3pm Dubai time"}
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("Thursday 3pm Dubai time works", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot_own_tz", slot="Thursday 3pm Dubai time")


@pytest.mark.parametrize(
    "slot",
    ["3pm UK time", "Dubai time", "15:00 GMT+4", "10am EST", "11:00 CET", "в 15 по Москве", "15:00 мск",
     "3pm your time", "по лондонскому времени", "Monday London", "local time 9am"],
)
def test_zone_named(slot):
    assert warmup.TZ_NAMED.search(slot)


@pytest.mark.parametrize(
    "slot", ["any time", "Thursday 3pm", "lunch time tomorrow", "same time tomorrow", "this time next week", "Tuesday"]
)
def test_zone_not_named(slot):
    assert not warmup.TZ_NAMED.search(slot)


@pytest.mark.parametrize(
    "slot, node",
    [
        ("x" * 40, "booked_slot"),
        ("x" * 41, "booked_slot_long"),
        ("short…", "booked_slot_long"),
        ("Thursday UTC", "booked_slot_own_tz"),
        ("", "booked_slot"),
    ],
)
def test_booked_slot_node(slot, node):
    assert warmup.booked_slot_node(load("warmup_script.json"), slot) == node


# ------------------------------------------- 10.12: review of GPT and Gemini


def only_available(w, keep):
    stock = fresh_stock()
    for home in stock["homes"]:
        if home["id"] not in keep:
            home["available"] = False
    w.flow.warmup_homes = stock
    w.flow.save()
    return stock


def test_one_exact_home_says_it_matches_with_from_before_a_from_price(w):
    w.flow.warmup_script["carousel"]["single_caption"] = "MATCH {price_from}${usd} {title}"
    w.flow.warmup_script["carousel"]["price_from_word"] = "From "
    w.flow.save()
    dialogue = dialogue_for(w.flow, dict(SIFAH_VILLA))  # Sifah "Villa": Raya only
    warmup.start(dialogue.id)
    assert body_of(last(w.bot)) == "MATCH From $516,506 Single-storey villa on golf or park"


def test_one_closest_home_never_says_it_matches(w):
    only_available(w, {"sifah-heights"})
    dialogue = dialogue_for(w.flow, {**SIFAH_VILLA, "property_type": "Chalet"})  # no chalet in Sifah
    warmup.start(dialogue.id)
    text = body_of(last(w.bot))
    assert text.startswith("TEST CLOSEST CAPTION: the nearest homes.\n\nFinished one-bedroom apartment")
    assert "TEST SINGLE" not in text
    # With its own text in the script:
    w.flow.warmup_script["carousel"]["single_closest_caption"] = "CLOSEST ONE {title} {price_from}${usd}"
    w.flow.save()
    other = dialogue_for(w.flow, {**SIFAH_VILLA, "property_type": "Chalet"}, phone=CUSTOMER_2)
    warmup.start(other.id)
    assert body_of(last(w.bot)) == "CLOSEST ONE Finished one-bedroom apartment $169,983"


def test_one_home_of_the_other_coast_uses_the_other_coast_caption(w):
    only_available(w, {"salalah-06", "salalah-08", "salalah-09", "sifah-raya"})
    dialogue = dialogue_for(  # a home page lead shown the Salalah villas
        w.flow, dict(HOME_VILLA), homes_shown=["salalah-06", "salalah-08"], communities_shown=["hawana-salalah"]
    )
    warmup.process(dialogue.id, tap("waq:go:@other_coast", "Show other coast", "wamid.O"))
    text = body_of(last(w.bot))
    assert text.startswith("TEST OTHER: homes at *Jebel Sifah*.\n\nSingle-storey villa on golf or park · Raya")


def test_plan_button_title_by_resort(w):
    w.flow.warmup_script["carousel"]["button_pdf_by_resort"] = {"jebel-sifah": "Home details"}
    w.flow.save()
    dialogue = dialogue_for(w.flow, {"community_slug": "", "property_type": "Villa"})  # both resorts
    warmup.start(dialogue.id)
    cards = last(w.bot)["interactive"]["action"]["cards"]
    titles = {c["action"]["buttons"][0]["quick_reply"]["id"]: c["action"]["buttons"][0]["quick_reply"]["title"]
              for c in cards}
    assert titles["waq:pdf:sifah-raya"] == "Home details"
    assert titles["waq:pdf:salalah-06"] == "PDF & floor plan"
    # Same number and type of buttons on every card (Meta's rule).
    assert {tuple(b["type"] for b in c["action"]["buttons"]) for c in cards} == {("quick_reply", "quick_reply")}
    bad = copy.deepcopy(w.flow.warmup_script)
    bad["carousel"]["button_pdf_by_resort"] = {"jebel-sifah": "A title that is far too long"}
    assert any("button_pdf_by_resort" in e for e in scenario.validate(bad))


def test_a_read_topic_gives_its_button_to_an_unread_one(w):
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:why", "Why Oman & rentals", "wamid.1"))
    assert [b["reply"]["title"] for b in last(w.bot)["interactive"]["action"]["buttons"]] == [
        "Payment & buying", "Choose call time", "Not ready yet",
    ]
    warmup.process(dialogue.id, tap("waq:go:pay", "Payment & buying", "wamid.2"))
    # pay offers "Why Oman & rentals" - already read: Compare two coasts in its place.
    payload = last(w.bot)
    assert [b["reply"]["title"] for b in payload["interactive"]["action"]["buttons"]] == [
        "Choose call time", "Compare two coasts", "Not ready yet",
    ]
    assert button_ids(payload) == ["waq:go:@call", "waq:go:coasts", "waq:go:notready"]
    dialogue.refresh_from_db()
    assert dialogue.seen_nodes == ["why", "pay"]
    # The typed title of the replacement is that tap.
    warmup.process(dialogue.id, text_message("compare two coasts", "wamid.3"))
    assert body_of(last(w.bot)) == node_text(w.flow, "coasts")
    # Every topic read: the plan's "Payment & buying" is dropped.
    warmup.process(dialogue.id, tap("waq:pdf:salalah-06~0", "PDF & floor plan", "wamid.4"))
    assert [b["reply"]["title"] for b in last(w.bot)["interactive"]["action"]["buttons"]] == [
        "Choose call time", "Not ready yet",
    ]


def test_show_other_coast_is_not_offered_once_both_resorts_were_shown(w):
    dialogue = dialogue_for(w.flow, {"community_slug": "", "property_type": "Villa"})
    warmup.start(dialogue.id)
    dialogue.refresh_from_db()
    assert sorted(dialogue.communities_shown) == ["hawana-salalah", "jebel-sifah"]
    warmup.process(dialogue.id, tap("waq:go:coasts", "Compare two coasts", "wamid.1"))
    assert button_ids(last(w.bot)) == ["waq:go:@call", "waq:go:notready"]
    # One resort shown: the button stays.
    one = dialogue_for(w.flow, dict(HOME_VILLA), phone=CUSTOMER_2, communities_shown=["hawana-salalah"])
    warmup.process(one.id, tap("waq:go:coasts", "Compare two coasts", "wamid.2"))
    assert button_ids(last(w.bot)) == ["waq:go:@other_coast", "waq:go:@call", "waq:go:notready"]


def test_prices_in_a_node_come_from_the_stock(w):
    nodes = w.flow.warmup_script["nodes"]
    nodes["coasts"]["text"] = (
        "Sifah from ${usd_sifah_heights} (OMR {omr_sifah_heights}); Salalah from ${usd_min_hawana_salalah}; "
        "4BR keys in {keys_salalah_09} mo at ${usd_salalah_09}"
    )
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:coasts", "Compare two coasts", "wamid.1"))
    assert body_of(last(w.bot)) == (
        "Sifah from $169,983 (OMR 65,378); Salalah from $245,466; 4BR keys in 7 mo at $1,085,546"
    )
    # A new price sheet changes the text with the cards.
    stock = copy.deepcopy(w.flow.warmup_homes)
    next(h for h in stock["homes"] if h["id"] == "sifah-heights")["usd"] = 171000
    w.flow.warmup_homes = stock
    w.flow.save()
    other = dialogue_for(w.flow, phone=CUSTOMER_2)
    warmup.process(other.id, tap("waq:go:coasts", "Compare two coasts", "wamid.2"))
    assert body_of(last(w.bot)).startswith("Sifah from $171,000")


def test_a_price_of_a_sold_out_home_is_never_sent(w):
    w.flow.warmup_script["nodes"]["coasts"]["text"] = "Raya from ${usd_sifah_raya}"
    w.flow.save()
    stock = copy.deepcopy(w.flow.warmup_homes)
    next(h for h in stock["homes"] if h["id"] == "sifah-raya")["available"] = False
    assert homes.stock_placeholder_problems(w.flow.warmup_script, stock) == [
        "nodes.coasts: {usd_sifah_raya} is not in the stock"
    ]
    # Saving a flow whose script quotes it is refused ...
    w.flow.warmup_homes = stock
    with pytest.raises(ValidationError) as caught:
        w.flow.full_clean()
    assert "usd_sifah_raya" in str(caught.value)
    # ... and a send (stock changed from a shell) is not made: alert + a person.
    WaqFlow.objects.filter(pk=w.flow.pk).update(warmup_homes=stock)
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:coasts", "Compare two coasts", "wamid.1")) == warmup.MISCONFIGURED
    assert payloads(w.bot) == []
    assert any("usd_sifah_raya" in alert for alert in w.bot.alerts)


def test_stock_placeholders_are_valid_in_nodes_only(w):
    script = copy.deepcopy(w.flow.warmup_script)
    script["nodes"]["notready"]["text"] = "From ${usd_min_jebel_sifah} / {omr_salalah_10} / {keys_salalah_09}"
    assert scenario.validate(script) == []
    script["nodes"]["notready"]["text"] = "{price_of_salalah}"
    assert any("unknown placeholder" in e for e in scenario.validate(script))
    script["nodes"]["notready"]["text"] = "ok"
    script["carousel"]["caption"] = "from ${usd_min_jebel_sifah}"
    assert any("carousel.caption" in e for e in scenario.validate(script))


def test_stock_values(w):
    values = homes.stock_values(w.flow.warmup_homes)
    assert values["usd_salalah_10"] == "294,862" and values["omr_salalah_10"] == "113,408"
    assert values["keys_sifah_heights"] == "0" and values["keys_salalah_09"] == "7"
    assert values["usd_min_hawana_salalah"] == "245,466" and values["usd_min_jebel_sifah"] == "169,983"
    assert "usd_salalah_03" not in values  # sold out


@pytest.mark.parametrize(
    "text, slot",
    [("call me now", True), ("Now is fine", True), ("call me right now", True), ("Can I move in next week?", False),
     ("Not right now", False), ("not now", False), ("Not yet, maybe later", False), ("Не сейчас", False),
     ("Not now, maybe Thursday 3pm", True), ("Not today, Thursday 3pm", True)],
)
def test_time_reading_after_review(text, slot):
    assert warmup.looks_like_time(text) is slot


def test_call_me_now_after_the_call_fallback_books(w):
    dialogue = dialogue_for(w.flow)
    ask_for_a_time(w, dialogue)
    assert warmup.process(dialogue.id, text_message("call me now", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="call me now")
    other = dialogue_for(w.flow, phone=CUSTOMER_2)
    warmup.process(other.id, tap("waq:go:@call", "Choose call time", "wamid.ASK2"))
    assert warmup.process(other.id, text_message("Can I move in next week?", "wamid.C")) == "holding (sent)"


def test_holding_notifies_a_person_at_once_without_a_tap(w):
    """3.7и: the question goes to a person with the holding message itself,
    "Wait for reply here" is not needed for that (it only makes the bot step out)."""
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("Is there a school nearby?", "wamid.1"))
    assert body_of(last(w.bot)) == node_text(w.flow, "holding")
    assert [t for _, kind, t in w.notified if kind == notify.KIND_QUESTION][0].endswith("Is there a school nearby?")
    assert state(dialogue) == WaqDialogue.STATE_ACTIVE


# --------------------------------------- 10.12: texts v2, titles typed as text


def test_typed_card_button_of_a_one_home_message_is_the_tap(w):
    """"Home details" / "Book a call" typed after a one-home message do what
    the tap does (the carousel's are not remembered: several cards share a title)."""
    w.flow.warmup_script["carousel"]["button_pdf_by_resort"] = {"jebel-sifah": "Home details"}
    w.flow.save()
    tapped = dialogue_for(w.flow, dict(SIFAH_VILLA))  # Sifah "Villa": Raya only, one message
    typed = dialogue_for(w.flow, dict(SIFAH_VILLA), phone=CUSTOMER_2)
    for dialogue in (tapped, typed):
        warmup.start(dialogue.id)
    assert [b["reply"]["title"] for b in last(w.bot)["interactive"]["action"]["buttons"]] == [
        "Home details", "Book a call",
    ]
    warmup.process(tapped.id, interactive_tap("waq:pdf:sifah-raya", "Home details", "wamid.T1"))
    after_tap = body_of(last(w.bot))
    warmup.process(typed.id, text_message("  home DETAILS ", "wamid.T2"))
    assert body_of(last(w.bot)) == after_tap
    for dialogue in (tapped, typed):
        dialogue.refresh_from_db()
        assert dialogue.last_node in ("plan", "plan_missing")
    assert warmup.process(typed.id, text_message("Book a call", "wamid.T3")) == "sent"
    typed.refresh_from_db()
    assert typed.book_card_id == "sifah-raya"


def test_typed_card_title_after_a_carousel_is_not_a_tap(w):
    dialogue = dialogue_for(w.flow)  # Salalah villas: a carousel
    warmup.start(dialogue.id)
    assert last(w.bot)["interactive"]["type"] == "carousel"
    title = scenario.carousel(w.flow.warmup_script)["button_pdf"]
    assert warmup.process(dialogue.id, text_message(title, "wamid.C1")) == "holding (sent)"


@pytest.mark.skipif(not os.environ.get("WAQ_WARMUP_REAL_DIR"), reason="WAQ_WARMUP_REAL_DIR is not set")
def test_real_script_titles_typed_as_text_are_taps():
    """Every button title of the real script (v3: "How renting works",
    "Compare the resorts" on the home page only, "Book a 10-min call" on a
    resort's page, Sifah's "Home details"), typed, is read as its button."""
    real = Path(os.environ["WAQ_WARMUP_REAL_DIR"])
    script = json.loads((real / "warmup-script.json").read_text(encoding="utf-8"))
    stock = json.loads((real / "homes-2026-12-07.json").read_text(encoding="utf-8"))
    assert scenario.validate(script) == []
    assert homes.stock_placeholder_problems(script, stock) == []
    assert [title for _go, title in scenario.topics(script)] == [
        "How renting works", "How payment works", "Compare the resorts",
    ]
    for entry in homes.COMMUNITIES:
        assert [title for _go, title in scenario.topics(script, entry)] == ["How renting works", "How payment works"]
        bridge = scenario.entry_nodes(script, entry)["bridge"]
        assert [b["go"] for b in bridge["buttons"]] == ["why", "pay", "@call"]
        assert "coasts" not in scenario.reachable_nodes(script, entry)
    assert scenario.bridge_delay(script) == 30
    assert scenario.type_caption(script)
    assert [b["title"] for b in scenario.nodes(script)["holding"]["buttons"]] == ["Choose call time"]
    # No subscription (10.12): no @updates button, no updates_done node.
    real_nodes = scenario.nodes(script)
    assert "updates_done" not in real_nodes
    assert [b["go"] for b in real_nodes["notready"]["buttons"]] == ["@call", "@stop"]
    assert [b["go"] for b in real_nodes["nudge"]["buttons"]] == ["@call", "@stop"]
    assert [b["title"] for b in real_nodes["nudge"]["buttons"]] == ["Choose call time", "No more messages"]
    assert "guide" not in real_nodes
    assert not any(b.get("go") == "guide" for node in real_nodes.values() for b in node.get("buttons") or [])
    checked = 0
    for entry in ("",) + homes.COMMUNITIES:
        for node_id, node in scenario.entry_nodes(script, entry).items():
            buttons = warmup._reply_buttons(node_id, node, None, script, entry)
            for button in buttons:
                assert len(button["title"]) <= scenario.BUTTON_TITLE_MAX
                assert warmup.match_button(buttons, f" {button['title'].upper()} ") == button["id"], (node_id, button)
                checked += 1
    assert checked >= 60
    carousel = scenario.carousel(script)
    for card_id, pdf_title in (("sifah-raya", "Home details"), ("salalah-06", "Floor plan & specs")):
        buttons = warmup._card_buttons(carousel, homes.find_card(stock, card_id))
        assert [b["title"] for b in buttons] == [pdf_title, "Book a call"]
        for button in buttons:
            assert warmup.match_button(buttons, button["title"].lower()) == button["id"]


# ------------------------- 10.12: the customer's zone from the lead (client_timezone)

UK = "+447400123456"
RU = "+79161234567"


@pytest.mark.parametrize(
    "phone, value, zone, source",
    [
        (RU, "Asia/Dubai", "Asia/Dubai", "browser"),  # a Russian number living in Dubai
        (UK, None, "Europe/London", "phone"),
        (UK, "missing", "Europe/London", "phone"),
        (UK, "", "Europe/London", "phone"),
        (UK, "   ", "Europe/London", "phone"),
        (UK, "UTC", "Europe/London", "phone"),
        (UK, "utc", "Europe/London", "phone"),
        (UK, "Etc/GMT+3", "Europe/London", "phone"),
        (UK, "Etc/UTC", "Europe/London", "phone"),
        (UK, "etc/utc", "Europe/London", "phone"),
        (UK, "GMT", "Europe/London", "phone"),
        (UK, "gmt+0", "Europe/London", "phone"),
        (UK, "GMT-0", "Europe/London", "phone"),
        (UK, "GMT0", "Europe/London", "phone"),
        (UK, "UCT", "Europe/London", "phone"),
        (UK, "Universal", "Europe/London", "phone"),
        (UK, "Zulu", "Europe/London", "phone"),
        (UK, "Greenwich", "Europe/London", "phone"),
        (UK, "Not/AZone", "Europe/London", "phone"),
        (UK, 123, "Europe/London", "phone"),
        (UK, ["Asia/Tokyo"], "Europe/London", "phone"),
        (UK, {"zone": "Asia/Tokyo"}, "Europe/London", "phone"),
        (UK, "x" * 500, "Europe/London", "phone"),
        (UK, "../../etc/passwd", "Europe/London", "phone"),
        (UK, "Asia/Tokyo\x00", "Europe/London", "phone"),
        (CUSTOMER, "Not/AZone", "Asia/Dubai", "default"),  # an unknown country: Dubai
        (CUSTOMER, "UTC", "Asia/Dubai", "default"),
        (CUSTOMER, None, "Asia/Dubai", "default"),
        (RU, "  europe/london  ", "Europe/London", "browser"),  # case and spaces
        (RU, "ASIA/TOKYO", "Asia/Tokyo", "browser"),
        (RU, "Europe/Kiev", "Europe/Kyiv", "browser"),  # old names by the current one
        (RU, "Asia/Calcutta", "Asia/Kolkata", "browser"),
        (RU, "America/Argentina/Buenos_Aires", "America/Argentina/Buenos_Aires", "browser"),
    ],
)
def test_client_timezone_order_of_sources(phone, value, zone, source):
    payload = dict(SALALAH_VILLA) if value == "missing" else {**SALALAH_VILLA, "client_timezone": value}
    got, got_source = warmup.localtime.client_timezone_with_source(phone, payload)
    assert (got.key, got_source) == (zone, source)
    assert warmup.localtime.client_timezone(phone, payload).key == zone


def test_client_timezone_without_a_payload_is_the_number_rule():
    for phone in (UK, RU, CUSTOMER, "garbage", ""):
        for payload in (None, {}, [], "Asia/Tokyo"):
            assert warmup.localtime.client_timezone(phone, payload) == warmup.localtime.display_timezone(phone)


@pytest.mark.parametrize(
    "zone, city",
    [
        ("Europe/London", "London"),
        ("America/Argentina/Buenos_Aires", "Buenos Aires"),
        ("Asia/Kolkata", "Kolkata"),
        ("Asia/Calcutta", "Kolkata"),
        ("Europe/Kyiv", "Kyiv"),
        ("Europe/Kiev", "Kyiv"),
        ("America/New_York", "New York"),
        ("Asia/Ho_Chi_Minh", "Ho Chi Minh"),
    ],
)
def test_tz_label_names_any_browser_zone(zone, city):
    payload = {"client_timezone": zone}
    assert warmup.tz_label({"tz_label": "{city} time"}, RU, payload) == f"{city} time"
    assert warmup.tz_label({}, RU, payload) == city


def test_tz_label_without_client_timezone_is_as_before():
    assert warmup.tz_label({"tz_label": "{city} time"}, UK, {"client_timezone": "Etc/UTC"}) == "London time"
    assert warmup.tz_label({"tz_label": "{city} time"}, UK) == "London time"


def _in_tokyo():
    return {**SALALAH_VILLA, "client_timezone": "Asia/Tokyo"}


def test_browser_zone_fills_tz_of_the_call_fallback_and_the_slot_booking(w):
    """A UK number whose browser is in Tokyo: {tz} and the zone for people
    are Tokyo's, not London's."""
    payload = _in_tokyo()
    dialogue = dialogue_for(w.flow, payload=payload, phone=UK)
    tz = warmup.tz_label(w.flow.warmup_script, UK, payload)
    assert "Tokyo" in tz and "London" not in tz
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.ASK"))
    assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback", tz=tz)
    assert warmup.process(dialogue.id, tap("waq:go:@slot:1", "whatever", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Tomorrow afternoon", tz=tz)
    comments = comments_of(w.bot)
    assert any("клиент выбрал время: Tomorrow afternoon (Asia/Tokyo) · у клиента сейчас" in c for c in comments)
    assert comments[-2].endswith("(Asia/Tokyo)")  # the hand-over: the local time is Tokyo's
    assert not any("Europe/London" in comment for comment in comments)


def test_browser_zone_in_a_typed_slot_booking(w):
    payload = _in_tokyo()
    dialogue = dialogue_for(w.flow, payload=payload, phone=UK)
    tz = warmup.tz_label(w.flow.warmup_script, UK, payload)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.ASK"))
    assert warmup.process(dialogue.id, text_message("Thursday 3pm", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked_slot", slot="Thursday 3pm", tz=tz)
    assert any("Thursday 3pm (Asia/Tokyo)" in comment for comment in comments_of(w.bot))


def test_browser_zone_in_the_form_booking_and_its_data(w):
    w.flow.warmup_script["form_fields"] = {"day": "date", "time": "slot", "format": "format"}
    w.flow.warmup_call_flow_id = "1234567890"
    w.flow.warmup_call_flow_screen = "BOOK_CALL"
    w.flow.warmup_script["flow_data"] = {"tz_label": "Times in {tz}", "min_date": "{min_date}"}
    w.flow.save()
    payload = _in_tokyo()
    dialogue = dialogue_for(w.flow, payload=payload, phone=UK)
    tz = warmup.tz_label(w.flow.warmup_script, UK, payload)
    warmup.process(dialogue.id, tap("waq:go:@call", message_id="wamid.A"))
    data = last(w.bot)["interactive"]["action"]["parameters"]["flow_action_payload"]["data"]
    tokyo_today = timezone.now().astimezone(warmup.localtime.client_timezone(UK, payload)).date()
    assert data == {"tz_label": f"Times in {tz}", "min_date": (tokyo_today + timedelta(days=1)).isoformat()}
    form = {"date": "2026-12-11", "slot": "10:30", "format": "Zoom", "flow_token": f"waq:{dialogue.id}"}
    message = {"id": "wamid.F", "type": "interactive", "text": hooks.FORM_TEXT, "payload": "waq:form", "form": form}
    assert warmup.process(dialogue.id, message) == "booked (sent)"
    assert body_of(last(w.bot)) == node_text(w.flow, "booked", day="Fri 11 Dec", time="10:30", format="Zoom", tz=tz)
    assert any("клиент выбрал время: Fri 11 Dec, 10:30, Zoom (Asia/Tokyo)" in c for c in comments_of(w.bot))


def test_blank_browser_zone_keeps_the_number_in_the_booking(w):
    payload = {**SALALAH_VILLA, "client_timezone": "Etc/UTC"}
    dialogue = dialogue_for(w.flow, payload=payload, phone=UK)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.ASK"))
    assert body_of(last(w.bot)) == node_text(w.flow, "call_fallback", tz=warmup.tz_label(w.flow.warmup_script, UK))
    warmup.process(dialogue.id, tap("waq:go:@slot:1", "whatever", "wamid.B"))
    assert any("клиент выбрал время: Tomorrow afternoon (Europe/London)" in c for c in comments_of(w.bot))
