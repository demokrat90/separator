"""The call step (v4, 11.12): any call button hands the deal to the manager at
once (stage, responsible, comment, notification), once per dialogue; the call
node's time buttons follow the customer's local hour (day_buttons); the answer
(@asap, a time button, a typed time) is the second comment and notification,
the bot answers once and is out; {manager} by entry; a dialogue begun on an
older script (old call_fallback buttons) still books. Texts are synthetic."""

import copy
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from separator.waq import homes, notify, scenario, warmup
from separator.waq.models import WaqDialogue, WaqEvent

from .conftest import CUSTOMER, CUSTOMER_2
from .test_reply import bot, comments_of, llm, notified, text_message  # noqa: F401
from .test_warmup import (  # noqa: F401
    HOME_VILLA,
    SALALAH_VILLA,
    SIFAH_VILLA,
    body_of,
    button_ids,
    dialogue_for,
    last,
    llm_on,
    model,
    payloads,
    queued,
    tap,
    uploads,
    w,
    wflow,
)

pytestmark = pytest.mark.django_db

DAY = [
    {"title": "As soon as possible", "go": "@asap"},
    {"title": "Later today", "go": "@slot"},
    {"title": "Tomorrow", "go": "@slot"},
]
NIGHT = [
    {"title": "As soon as possible", "go": "@asap"},
    {"title": "Tomorrow morning", "go": "@slot"},
    {"title": "Tomorrow afternoon", "go": "@slot"},
]
OLD_BUTTONS = [  # the v3 call_fallback, as remembered in a live dialogue
    {"id": "waq:go:@slot:0", "title": "Tomorrow morning", "node": "call_fallback"},
    {"id": "waq:go:@slot:1", "title": "Tomorrow afternoon", "node": "call_fallback"},
    {"id": "waq:go:notready", "title": "Not ready yet", "node": "call_fallback"},
]


def make_v4(script):
    script = copy.deepcopy(script)
    nodes = script["nodes"]
    nodes["call_fallback"] = {
        "text": "TEST CALL_FALLBACK {manager} {tz}",
        "buttons": copy.deepcopy(NIGHT),
        "day_buttons": {"from_hour": 8, "to_hour": 17, "buttons": copy.deepcopy(DAY)},
    }
    nodes["card_call_fallback"] = {
        "text": "TEST CARD_CALL_FALLBACK {home_label} {manager} {tz}",
        "buttons": copy.deepcopy(NIGHT),
        "day_buttons": {"from_hour": 8, "to_hour": 17, "buttons": copy.deepcopy(DAY)},
    }
    nodes["booked_asap"] = {"text": "TEST BOOKED_ASAP", "buttons": []}
    script["phrases"] = {
        "manager_salalah": "TEST SALALAH MANAGER",
        "manager_sifah": "TEST SIFAH MANAGER",
        "manager": {
            "text": "TEST HOME MANAGER",
            "by_entry": {"hawana-salalah": "{manager_salalah}", "jebel-sifah": "{manager_sifah}"},
        },
    }
    return script


@pytest.fixture()
def v4(w):
    w.flow.warmup_script = make_v4(w.flow.warmup_script)
    w.flow.save()
    return w


def at_local(monkeypatch, hour, minute=0, phone=CUSTOMER, payload=None):
    """warmup.clock() at this local time of the customer (today)."""
    zone = warmup.localtime.client_timezone(phone, payload)
    moment = datetime(2026, 12, 11, hour, minute, tzinfo=zone)
    monkeypatch.setattr(warmup, "clock", lambda: moment)
    return moment


def titles(payload):
    return [b["reply"]["title"] for b in payload["interactive"]["action"]["buttons"]]


def deal_updates(w):
    return [data for method, data in w.bot.bitrix if method == "crm.deal.update" and "C1:BOOKED" in str(data)]


def booked_notes(w):
    return [text for _deal, kind, text in w.notified if kind == notify.KIND_BOOKED]


def zone_key(phone=CUSTOMER, payload=None):
    return warmup.zone_name(phone, payload)


def render(w, node_id, payload=None, phone=CUSTOMER, **values):
    entry = scenario.entry(payload)
    values.setdefault("tz", warmup.tz_label(w.flow.warmup_script, phone, payload))
    node = scenario.entry_nodes(w.flow.warmup_script, entry)[node_id]
    return scenario.render(node["text"], {**scenario.phrases(w.flow.warmup_script, entry), **values})


# ------------------------------------------------------------- the hand-over


def test_call_tap_hands_the_deal_over_at_once(v4, monkeypatch):
    w = v4
    at_local(monkeypatch, 21, 5)
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A")) == warmup.SENT
    # Stage and responsible, the contact too.
    assert deal_updates(w) == [{"id": dialogue.deal_id, "fields": {"STAGE_ID": "C1:BOOKED", "ASSIGNED_BY_ID": 31}}]
    assert ("crm.contact.update", {"id": "501", "fields": {"ASSIGNED_BY_ID": 31}}) in w.bot.bitrix
    text = f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время не назвал · у клиента сейчас 21:05 ({zone_key()})"
    assert comments_of(w.bot) == [text]
    assert booked_notes(w) == [text]
    # One message: the call fallback with the night buttons; the bot still answers.
    assert len(payloads(w.bot)) == 1
    assert body_of(last(w.bot)) == render(w, "call_fallback", SALALAH_VILLA)
    assert titles(last(w.bot)) == ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"]
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_ACTIVE and dialogue.last_node == "call_fallback"
    assert list(dialogue.booking) == ["requested_at"] and dialogue.booked_at is None
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__step="call requested").count() == 1
    # No open line note "the bot is out": it is not out yet.
    assert w.flow.warmup_script["openline_notes"]["booked"] not in [e["args"][2] for e in w.bot.open_line]


def test_card_call_tap_hands_over_with_the_home(v4, monkeypatch):
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:book:salalah-06~1", "Book a call", "wamid.A"))
    assert len(deal_updates(w)) == 1
    assert comments_of(w.bot) == [
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время не назвал · у клиента сейчас 12:00 ({zone_key()})"
        " · дом: Three-bedroom villa, single storey"
    ]
    assert body_of(last(w.bot)) == render(
        w, "card_call_fallback", SALALAH_VILLA, home_label="Three-bedroom villa, single storey · Lubana Island"
    )
    assert titles(last(w.bot)) == ["As soon as possible", "Later today", "Tomorrow"]


def test_call_taps_again_never_repeat_the_hand_over(v4, monkeypatch):
    """@call twice, a card's "Book a call", the bridge's "Book a 10-min call",
    the same tap redelivered: one stage change, one "попросил звонок"."""
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A")) == "duplicate"
    warmup.process(dialogue.id, tap("waq:go:@call", "Book a 10-min call", "wamid.B"))
    warmup.process(dialogue.id, tap("waq:book:salalah-06~1", "Book a call", "wamid.C"))
    assert len(payloads(w.bot)) == 3  # each tap still gets the call node
    assert len(deal_updates(w)) == 1
    assert len(booked_notes(w)) == 1 and len(comments_of(w.bot)) == 1
    assert WaqEvent.objects.filter(kind=WaqEvent.KIND_WARMUP, data__step="call requested again").count() == 2
    # The time chosen afterwards: the home of the latest card is in it, no new stage change.
    warmup.process(dialogue.id, tap("waq:go:@slot:d1", "Later today", "wamid.D"))
    assert len(deal_updates(w)) == 1
    assert booked_notes(w)[-1] == (
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: Later today ({zone_key()}) · у клиента сейчас 12:00"
        f" ({zone_key()}) · дом: Three-bedroom villa, single storey"
    )


def test_hand_over_only_while_the_dialogue_answers_and_the_flow_sends(v4):
    w = v4
    dialogue = dialogue_for(w.flow, state=WaqDialogue.STATE_HUMAN)
    assert warmup.hand_over(dialogue.id) == ""
    w.flow.warmup_enabled = False
    w.flow.save()
    other = dialogue_for(w.flow, phone=CUSTOMER_2)
    assert warmup.hand_over(other.id) == ""
    assert deal_updates(w) == [] and booked_notes(w) == []


def test_failed_deal_update_at_the_tap_is_reported_and_not_retried(v4):
    w = v4
    w.bot.failing.add("crm.deal.update")
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert any(k == notify.KIND_DEAL_NOT_UPDATED for _, k, _t in w.notified)
    assert any("call request, but the deal was not updated" in alert for alert in w.bot.alerts)
    calls = len([m for m, _d in w.bot.bitrix if m == "crm.deal.update"])
    warmup.process(dialogue.id, tap("waq:go:@asap", "As soon as possible", "wamid.B"))
    assert len([m for m, _d in w.bot.bitrix if m == "crm.deal.update"]) == calls


def test_the_models_call_hands_over_too(llm_on):
    w = llm_on
    w.flow.warmup_script = make_v4(w.flow.warmup_script)
    w.flow.save()
    w.model.answer = {"action": "call"}
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, text_message("Can someone call me?", "wamid.A"))
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 1


# ------------------------------------------------------- buttons by local hour


@pytest.mark.parametrize(
    "hour, minute, expected, ids",
    [
        (7, 0, ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"],
         ["waq:go:@asap", "waq:go:@slot:n1", "waq:go:@slot:n2"]),
        (7, 59, ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"], None),
        (8, 0, ["As soon as possible", "Later today", "Tomorrow"], None),
        (12, 0, ["As soon as possible", "Later today", "Tomorrow"],
         ["waq:go:@asap", "waq:go:@slot:d1", "waq:go:@slot:d2"]),
        (16, 59, ["As soon as possible", "Later today", "Tomorrow"], None),
        (17, 0, ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"], None),
        (21, 0, ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"], None),
    ],
)
def test_call_buttons_follow_the_customers_local_hour(v4, monkeypatch, hour, minute, expected, ids):
    w = v4
    at_local(monkeypatch, hour, minute)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert titles(last(w.bot)) == expected
    assert "Not ready yet" not in titles(last(w.bot))
    if ids:
        assert button_ids(last(w.bot)) == ids


def test_local_hour_is_the_browser_zone(v4, monkeypatch):
    """A UK number whose browser is in Tokyo: 12:00 in Tokyo is day."""
    w = v4
    payload = {**SALALAH_VILLA, "client_timezone": "Asia/Tokyo"}
    at_local(monkeypatch, 12, phone="+447400123456", payload=payload)
    dialogue = dialogue_for(w.flow, payload=payload, phone="+447400123456")
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert titles(last(w.bot)) == ["As soon as possible", "Later today", "Tomorrow"]
    assert comments_of(w.bot)[0].endswith("у клиента сейчас 12:00 (Asia/Tokyo)")


# ---------------------------------------------------------------- the answer


@pytest.mark.parametrize("hour", [7, 12])
def test_asap_books_with_booked_asap(v4, monkeypatch, hour):
    w = v4
    at_local(monkeypatch, hour, 30)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, tap("waq:go:@asap", "As soon as possible", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == "TEST BOOKED_ASAP"
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_BOOKED and dialogue.booked_at
    assert {k: v for k, v in dialogue.booking.items() if k != "requested_at"} == {
        "slot": "As soon as possible", "home": "",
    }
    assert dialogue.booking["requested_at"]
    assert len(deal_updates(w)) == 1  # the tap's only
    second = (
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: As soon as possible ({zone_key()})"
        f" · у клиента сейчас {hour:02d}:30 ({zone_key()})"
    )
    assert booked_notes(w)[1:] == [second] and comments_of(w.bot)[1:] == [second]
    assert w.flow.warmup_script["openline_notes"]["booked"] in [e["args"][2] for e in w.bot.open_line]
    assert warmup.process(dialogue.id, text_message("thanks", "wamid.C")) == "silent: booked"


def test_asap_typed_is_the_button(v4, monkeypatch):
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, text_message(" as soon as POSSIBLE ", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == "TEST BOOKED_ASAP"


@pytest.mark.parametrize(
    "hour, button_id, title",
    [
        (12, "waq:go:@slot:d1", "Later today"),
        (12, "waq:go:@slot:d2", "Tomorrow"),
        (21, "waq:go:@slot:n1", "Tomorrow morning"),
        (7, "waq:go:@slot:n2", "Tomorrow afternoon"),
    ],
)
def test_time_buttons_book_with_booked_slot(v4, monkeypatch, hour, button_id, title):
    w = v4
    at_local(monkeypatch, hour)
    dialogue = dialogue_for(w.flow, payload=dict(SIFAH_VILLA))
    warmup.process(dialogue.id, tap("waq:go:@call", "Book a 10-min call", "wamid.A"))
    # The title is the one sent (Meta's echo "whatever" is not used).
    assert warmup.process(dialogue.id, tap(button_id, "whatever", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", SIFAH_VILLA, slot=title)
    assert booked_notes(w)[1].startswith(f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: {title} ({zone_key()})")
    assert len(deal_updates(w)) == 1


def test_a_time_button_of_the_earlier_set_keeps_its_title(v4, monkeypatch):
    """The call node sent at 16:50 (day set) and again at 17:05 (night set):
    the first message's "Later today" still books "Later today"."""
    w = v4
    at_local(monkeypatch, 16, 50)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    at_local(monkeypatch, 17, 5)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.B"))
    warmup.process(dialogue.id, tap("waq:go:@slot:d1", "Later today", "wamid.C"))
    dialogue.refresh_from_db()
    assert dialogue.booking["slot"] == "Later today"


def test_typed_time_after_the_tap_books_with_the_customers_words(v4, monkeypatch):
    w = v4
    at_local(monkeypatch, 21)
    dialogue = dialogue_for(w.flow, payload=dict(HOME_VILLA))
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, text_message("*Thursday* 3pm please", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", HOME_VILLA, slot="Thursday 3pm please")
    assert booked_notes(w)[1] == (
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: Thursday 3pm please ({zone_key()})"
        f" · клиент написал: «*Thursday* 3pm please» · у клиента сейчас 21:00 ({zone_key()})"
    )
    assert len(deal_updates(w)) == 1


def test_text_without_a_time_after_the_tap_keeps_the_hand_over(v4, monkeypatch):
    """Item 5: a text that names no time goes to holding (once) and to a
    person, as before; the deal stays with the manager, the dialogue stays
    active: a time later (a button of the call node) still books, without a
    second stage change."""
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, text_message("What is the payment plan?", "wamid.B")) == "holding (sent)"
    assert [k for _, k, _t in w.notified if k == notify.KIND_QUESTION]
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_ACTIVE and list(dialogue.booking) == ["requested_at"]
    # Holding's own "Choose call time": the call node again, no second hand-over.
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.C"))
    warmup.process(dialogue.id, tap("waq:go:@slot:d2", "Tomorrow", "wamid.D"))
    assert state_of(dialogue) == WaqDialogue.STATE_BOOKED
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 2


def state_of(dialogue):
    dialogue.refresh_from_db()
    return dialogue.state


# ------------------------------------------ a dialogue begun on an older script


def old_dialogue(w, **fields):
    """A live dialogue that got the v3 call_fallback before v4 was loaded:
    no hand-over then (requested_at absent)."""
    return dialogue_for(w.flow, last_node="call_fallback", last_buttons=copy.deepcopy(OLD_BUTTONS), **fields)


@pytest.mark.parametrize("button_id, title", [("waq:go:@slot:0", "Tomorrow morning"), ("waq:go:@slot:1", "Tomorrow afternoon")])
def test_old_time_button_books_with_its_old_title(v4, monkeypatch, button_id, title):
    w = v4
    at_local(monkeypatch, 12)
    dialogue = old_dialogue(w)
    # The remembered title wins (the v4 node's index means another button now).
    assert warmup.process(dialogue.id, tap(button_id, "whatever", "wamid.B")) == "booked (sent)"
    dialogue.refresh_from_db()
    assert dialogue.booking == {"slot": title, "home": ""}
    # The first call request of the dialogue: the full hand-over here.
    assert len(deal_updates(w)) == 1
    assert booked_notes(w) == [
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время: {title} ({zone_key()})"
        f" · у клиента сейчас 12:00 ({zone_key()})"
    ]
    assert body_of(last(w.bot)) == render(w, "booked_slot", SALALAH_VILLA, slot=title)


def test_old_time_button_no_longer_remembered_uses_the_tapped_title(v4):
    w = v4
    dialogue = old_dialogue(w)
    WaqDialogue.objects.filter(pk=dialogue.pk).update(last_buttons=[])
    # The v4 node's plain index 1 is another button now: never read from it.
    assert warmup.process(dialogue.id, tap("waq:go:@slot:1", "Tomorrow afternoon", "wamid.B")) == "booked (sent)"
    dialogue.refresh_from_db()
    assert dialogue.booking["slot"] == "Tomorrow afternoon"


@pytest.mark.parametrize("typed, slot", [("Tomorrow morning", "Tomorrow morning"), ("Thursday 3pm", "Thursday 3pm")])
def test_old_dialogue_typed_title_or_time_books(v4, typed, slot):
    w = v4
    dialogue = old_dialogue(w)
    assert warmup.process(dialogue.id, text_message(typed, "wamid.B")) == "booked (sent)"
    dialogue.refresh_from_db()
    assert dialogue.booking["slot"] == slot
    assert len(deal_updates(w)) == 1


def test_old_not_ready_yet_still_gets_notready(v4):
    w = v4
    dialogue = old_dialogue(w)
    assert warmup.process(dialogue.id, tap("waq:go:notready", "Not ready yet", "wamid.B")) == warmup.SENT
    assert body_of(last(w.bot)) == render(w, "notready")
    assert deal_updates(w) == []


# ------------------------------------------------------------------ {manager}


@pytest.mark.parametrize(
    "payload, manager",
    [(SALALAH_VILLA, "TEST SALALAH MANAGER"), (SIFAH_VILLA, "TEST SIFAH MANAGER"), (HOME_VILLA, "TEST HOME MANAGER")],
)
def test_manager_by_entry(v4, monkeypatch, payload, manager):
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow, payload=dict(payload))
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert body_of(last(w.bot)).startswith(f"TEST CALL_FALLBACK {manager} ")


def test_phrases_by_entry():
    script = {"phrases": {"a": "A", "b": {"text": "home {a}", "by_entry": {"x-y": "{a} at x"}}}}
    assert scenario.phrases(script) == {"a": "A", "b": "home A"}
    assert scenario.phrases(script, "x-y") == {"a": "A", "b": "A at x"}
    assert scenario.phrases(script, "other") == {"a": "A", "b": "home A"}
    assert scenario.phrase_names(script) == {"a", "b"}


# ----------------------------------------------------------------- validation


def base_v4(w):
    return copy.deepcopy(w.flow.warmup_script)


@pytest.mark.parametrize(
    "change, error",
    [
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"].update(from_hour=17, to_hour=8),
         "nodes.call_fallback.day_buttons: from_hour and to_hour must be whole hours"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"].update(to_hour=25),
         "nodes.call_fallback.day_buttons: from_hour and to_hour"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"].update(buttons=[]),
         "nodes.call_fallback.day_buttons.buttons: must be a non-empty list"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"]["buttons"].append({"title": "X", "go": "@slot"}),
         "nodes.call_fallback.day_buttons.buttons: 4 buttons, max 3"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"]["buttons"][1].update(title="Later today, maybe evening"),
         "nodes.call_fallback.day_buttons.buttons[1]: button title"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"]["buttons"][1].update(go="@nope"),
         "nodes.call_fallback.day_buttons.buttons[1]: unknown action @nope"),
        (lambda s: s["nodes"]["call_fallback"]["day_buttons"].update(extra=1),
         "nodes.call_fallback.day_buttons: unknown key(s) extra"),
        (lambda s: s["nodes"]["call_fallback"].update(day_buttons=[]),
         "nodes.call_fallback.day_buttons: must be {from_hour, to_hour, buttons}"),
        (lambda s: s["nodes"]["call"].update(day_buttons={"from_hour": 8, "to_hour": 17, "buttons": DAY}),
         "nodes.call.day_buttons: a form node has no reply buttons"),
        (lambda s: s["nodes"]["call_fallback"].update(by_entry={"jebel-sifah": {"buttons": NIGHT}}),
         "nodes.call_fallback.by_entry.jebel-sifah: the buttons of a node with day_buttons may not differ"),
        (lambda s: s["nodes"].pop("booked_asap"), "needs the node booked_asap"),
        (lambda s: s["phrases"]["manager"].update(text="{tz}"), "phrases.manager.text: only plain phrases"),
        (lambda s: s["phrases"]["manager"]["by_entry"].update({"jebel-sifah": "{manager}"}),
         "phrases.manager.by_entry.jebel-sifah: only plain phrases"),
        (lambda s: s["phrases"]["manager"]["by_entry"].update({"Bad Slug": "x"}),
         "phrases.manager.by_entry.Bad Slug: not a community_slug"),
        (lambda s: s["phrases"]["manager"].update(other="x"), "phrases.manager: only text and by_entry"),
        (lambda s: s["phrases"]["manager"].update(text=""), "phrases.manager.text: must be a non-empty text"),
    ],
)
def test_validator_checks_day_buttons_asap_and_entry_phrases(v4, change, error):
    script = base_v4(v4)
    assert scenario.validate(script) == []
    change(script)
    errors = scenario.validate(script)
    assert any(error in e for e in errors), errors


def test_booked_asap_is_reachable_and_slot_index():
    assert "booked_asap" in scenario.SENT_BY_CODE
    assert scenario.slot_index("waq:go:@slot:d1") == ("d", 1)
    assert scenario.slot_index("waq:go:@slot:n2") == ("n", 2)
    assert scenario.slot_index("waq:go:@slot:0") == ("", 0)
    assert scenario.slot_index("waq:go:@asap") == (None, None)


# ------------------------------------------------------------ the real script


@pytest.mark.skipif(not os.environ.get("WAQ_WARMUP_REAL_DIR"), reason="WAQ_WARMUP_REAL_DIR is not set")
def test_real_script_v4_call_step():
    real = Path(os.environ["WAQ_WARMUP_REAL_DIR"])
    script = json.loads((real / "warmup-script.json").read_text(encoding="utf-8"))
    stock = json.loads((real / "homes-2026-12-07.json").read_text(encoding="utf-8"))
    assert scenario.validate(script) == []
    assert homes.stock_placeholder_problems(script, stock) == []
    nodes = scenario.nodes(script)
    for node_id in ("call_fallback", "card_call_fallback"):
        node = nodes[node_id]
        assert [b["title"] for b in node["buttons"]] == ["As soon as possible", "Tomorrow morning", "Tomorrow afternoon"]
        assert [b["go"] for b in node["buttons"]] == ["@asap", "@slot", "@slot"]
        day = node["day_buttons"]
        assert (day["from_hour"], day["to_hour"]) == (8, 17)
        assert [b["title"] for b in day["buttons"]] == ["As soon as possible", "Later today", "Tomorrow"]
        assert "{manager}" in node["text"]
    assert "booked_asap" in nodes
    # {manager}: each resort's own phrase; the home page's differs from both.
    managers = {entry: scenario.phrases(script, entry)["manager"] for entry in ("",) + homes.COMMUNITIES}
    assert managers["hawana-salalah"] == script["phrases"]["manager_salalah"]
    assert managers["jebel-sifah"] == script["phrases"]["manager_sifah"]
    assert managers[""] == script["phrases"]["manager"]["text"]
    assert len(set(managers.values())) == 3
    # Spec ed. 2: the booking texts promise no schedule check, no confirmation, no chat answer.
    for entry in ("",) + homes.COMMUNITIES:
        entry_nodes = scenario.entry_nodes(script, entry)
        for node_id in ("call_fallback", "card_call_fallback", "booked", "booked_asap", "booked_slot",
                        "booked_slot_own_tz", "booked_slot_long"):
            if node_id == "booked":
                continue  # the form's answer: the form is off (unchanged by v4)
            text = entry_nodes[node_id]["text"].lower()
            for banned in ("schedule", "confirm", "right here", "in this chat"):
                assert banned not in text, (entry, node_id, banned)


# ---------------------------------- typed "now" / "asap", the call note (v4 b)


@pytest.mark.parametrize("typed", ["now", "  NOW!  ", "Right now.", "right   now", "asap", "ASAP!!", "As soon as possible", "as soon as possible..."])
@pytest.mark.parametrize("how", ["call", "card"])
def test_typed_now_or_asap_as_the_whole_message_is_the_asap_button(v4, monkeypatch, typed, how):
    w = v4
    at_local(monkeypatch, 21)
    dialogue = dialogue_for(w.flow)
    if how == "call":
        warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    else:
        warmup.process(dialogue.id, tap("waq:book:salalah-06~1", "Book a call", "wamid.A"))
    assert warmup.process(dialogue.id, text_message(typed, "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == "TEST BOOKED_ASAP"
    assert state_of(dialogue) == WaqDialogue.STATE_BOOKED
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 2
    assert booked_notes(w)[1].startswith("AI: ЗАПИСЬ НА ЗВОНОК · клиент выбрал время: ")


@pytest.mark.parametrize(
    "typed, slot",
    [
        ("now is not good, tomorrow 3pm", "now is not good, tomorrow 3pm"),
        ("call me now", "call me now"),
        ("asap tomorrow", "asap tomorrow"),
        ("not now", None),  # not a time at all: holding
    ],
)
def test_now_inside_a_longer_text_is_an_ordinary_typed_time(v4, monkeypatch, typed, slot):
    w = v4
    at_local(monkeypatch, 21)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    result = warmup.process(dialogue.id, text_message(typed, "wamid.B"))
    if slot is None:
        assert result == "holding (sent)"
        return
    assert result == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", SALALAH_VILLA, slot=slot)
    dialogue.refresh_from_db()
    assert dialogue.booking["slot"] == slot


def test_typed_now_elsewhere_is_not_a_booking(v4):
    w = v4
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, text_message("now", "wamid.B")) == "holding (sent)"
    assert deal_updates(w) == []


def test_typed_asap_on_a_script_without_booked_asap_answers_booked_slot(w):
    """An old dialogue on the v3 fixture (no booked_asap node)."""
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert warmup.process(dialogue.id, text_message("asap", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", SALALAH_VILLA, slot="asap")


@pytest.mark.parametrize("text, expected", [
    ("now", True), (" Now. ", True), ("RIGHT NOW!", True), ("a.s.a.p", False), ("now please", False),
    ("not now", False), ("as soon as possible?", True), ("", False),
])
def test_is_asap(text, expected):
    assert warmup.is_asap(text) is expected


def open_line(w):
    return [e["args"][2] for e in w.bot.open_line]


def test_call_tap_sends_the_call_note_once(v4, monkeypatch):
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert open_line(w).count("TEST NOTE call_requested") == 1
    assert "TEST NOTE booked" not in open_line(w)
    warmup.process(dialogue.id, tap("waq:book:salalah-06~1", "Book a call", "wamid.B"))
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.C"))
    assert open_line(w).count("TEST NOTE call_requested") == 1
    warmup.process(dialogue.id, tap("waq:go:@slot:d1", "Later today", "wamid.D"))
    # The "booked" note after the time stays.
    assert open_line(w).count("TEST NOTE call_requested") == 1
    assert open_line(w).count("TEST NOTE booked") == 1


def test_no_call_note_in_the_script_sends_none(v4):
    w = v4
    del w.flow.warmup_script["openline_notes"]["call_requested"]
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    assert len(deal_updates(w)) == 1
    assert not any("call_requested" in note for note in open_line(w))


def test_unknown_note_key_is_still_refused(v4):
    script = base_v4(v4)
    script["openline_notes"]["call_request"] = "x"
    assert any("openline_notes.call_request: unknown key" in e for e in scenario.validate(script))


@pytest.mark.skipif(not os.environ.get("WAQ_WARMUP_REAL_DIR"), reason="WAQ_WARMUP_REAL_DIR is not set")
def test_real_script_has_the_call_note():
    real = Path(os.environ["WAQ_WARMUP_REAL_DIR"])
    script = json.loads((real / "warmup-script.json").read_text(encoding="utf-8"))
    assert scenario.note(script, "call_requested")
    assert scenario.note(script, "booked")


# ------------------------------------- review fixes on 625ffbc (reasoner-opus)


def test_asap_tap_on_a_script_without_booked_asap_answers_booked_slot(v4):
    """The script rolled back (no booked_asap), the code not: a tap on a v4
    message's "As soon as possible" still gets an answer."""
    w = v4
    dialogue = dialogue_for(w.flow)
    warmup.process(dialogue.id, tap("waq:go:@call", "Choose call time", "wamid.A"))
    del w.flow.warmup_script["nodes"]["booked_asap"]
    for node_id in ("call_fallback", "card_call_fallback"):  # v3: no @asap button, so still valid
        node = w.flow.warmup_script["nodes"][node_id]
        node["buttons"] = node["buttons"][1:]
        node["day_buttons"]["buttons"] = node["day_buttons"]["buttons"][1:]
    assert scenario.validate(w.flow.warmup_script) == []
    w.flow.save()
    assert warmup.process(dialogue.id, tap("waq:go:@asap", "As soon as possible", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", SALALAH_VILLA, slot="As soon as possible")
    assert not WaqEvent.objects.filter(kind=WaqEvent.KIND_MISCONFIGURED).exists()


def test_asap_tap_on_the_v3_fixture_answers_booked_slot(w):
    dialogue = dialogue_for(w.flow)
    assert "booked_asap" not in scenario.nodes(w.flow.warmup_script)
    assert warmup.process(dialogue.id, tap("waq:go:@asap", "As soon as possible", "wamid.B")) == "booked (sent)"
    assert body_of(last(w.bot)) == render(w, "booked_slot", SALALAH_VILLA, slot="As soon as possible")


@pytest.mark.parametrize("how", ["call", "card"])
def test_the_answer_goes_before_the_hand_over(v4, monkeypatch, how):
    """Bitrix and Telegram (up to 30 s each) never delay the customer's answer."""
    w = v4
    seen = []
    real = warmup.hand_over

    def spy(dialogue_id):
        seen.append(len(payloads(w.bot)))
        return real(dialogue_id)

    monkeypatch.setattr(warmup, "hand_over", spy)
    dialogue = dialogue_for(w.flow)
    button = "waq:go:@call" if how == "call" else "waq:book:salalah-06~1"
    warmup.process(dialogue.id, tap(button, "x", "wamid.A"))
    assert seen == [1]  # the call node was already sent when the hand-over began
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 1


@pytest.mark.parametrize("how", ["call", "card"])
def test_a_failed_answer_still_hands_the_deal_over(v4, how):
    w = v4
    w.bot.graph.error = "boom"
    dialogue = dialogue_for(w.flow)
    button = "waq:go:@call" if how == "call" else "waq:book:salalah-06~1"
    assert warmup.process(dialogue.id, tap(button, "x", "wamid.A")) == warmup.FAILED
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 1
    assert open_line(w).count("TEST NOTE call_requested") == 1
    dialogue.refresh_from_db()
    assert dialogue.booking.get("requested_at") and dialogue.state == WaqDialogue.STATE_ACTIVE


def test_a_misconfigured_answer_still_hands_the_deal_over(v4):
    w = v4
    w.flow.warmup_script["nodes"]["call_fallback"]["text"] = "TEST {usd_nope}"
    w.flow.save()
    dialogue = dialogue_for(w.flow)
    assert warmup.process(dialogue.id, tap("waq:go:@call", "x", "wamid.A")) == warmup.MISCONFIGURED
    assert len(deal_updates(w)) == 1


@pytest.mark.parametrize("how", ["call", "card"])
def test_an_unexpected_error_in_the_answer_still_hands_the_deal_over(v4, monkeypatch, how):
    """Not a Meta refusal nor a misconfigured script: any other exception in
    building or sending the answer must not lose the hand-over."""
    w = v4
    dialogue = dialogue_for(w.flow)

    def broken(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(warmup, "dialogue_send", broken)
    button = "waq:go:@call" if how == "call" else "waq:book:salalah-06~1"
    with pytest.raises(RuntimeError):
        warmup.process(dialogue.id, tap(button, "x", "wamid.A"))
    assert len(deal_updates(w)) == 1 and len(booked_notes(w)) == 1
    dialogue.refresh_from_db()
    assert dialogue.booking.get("requested_at")


def test_a_time_tapped_before_the_hand_over_ran_hands_over_once(v4, monkeypatch):
    """The time arrives while the call tap's hand-over has not run yet (it
    goes after the answer now): the booking hands over, the late hand-over
    finds the dialogue booked and does nothing."""
    w = v4
    at_local(monkeypatch, 12)
    dialogue = dialogue_for(w.flow)
    real = warmup.hand_over
    monkeypatch.setattr(warmup, "hand_over", lambda dialogue_id: "")
    warmup.process(dialogue.id, tap("waq:go:@call", "x", "wamid.A"))
    warmup.process(dialogue.id, tap("waq:go:@slot:d1", "Later today", "wamid.B"))
    assert real(dialogue.id) == ""
    assert len(deal_updates(w)) == 1
    assert booked_notes(w) == [
        f"AI: ЗАПИСЬ НА ЗВОНОК · клиент попросил звонок · время: Later today ({zone_key()})"
        f" · у клиента сейчас 12:00 ({zone_key()})"
    ]
