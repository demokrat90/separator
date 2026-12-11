"""Warmup v3: the lead's entry (its quiz page: a resort's page or the home
page) picks the node variants (by_entry) and the topics; a resort's lead never
gets the other resort (no comparison, no "other coast", closest homes of its
own resort only, none there: a person); one home type with several lots goes
as one "from" card (single_type_caption); the script's own placeholders
(phrases). Synthetic stock and texts only."""

import copy
import json

import pytest
from django.core.management import call_command
from django.utils import timezone

from separator.waq import homes, notify, scenario, warmup
from separator.waq.models import WaqDialogue

from .conftest import CUSTOMER_2
from .test_reply import bot, comments_of, interactive_tap, notified, text_message  # noqa: F401
from .test_warmup import (  # noqa: F401
    body_of,
    dialogue_for,
    last,
    load,
    payloads,
    queued,
    state,
    uploads,
    w,
    wflow,
)

pytestmark = pytest.mark.django_db

NORTH = "hawana-salalah"
SOUTH = "jebel-sifah"
NORTH_LEAD = {"community_slug": NORTH, "property_type": "Villa", "request": "", "house_name": ""}
SOUTH_LEAD = {"community_slug": SOUTH, "property_type": "Villa", "request": "", "house_name": ""}
HOME_LEAD = {"community_slug": "", "property_type": "Villa", "request": "", "house_name": ""}


def record(home_id, community, home_type, usd, lots=None, garden="", area="50 m²", **extra):
    """A synthetic stock record; lots: [(label, usd)]."""
    home = {
        "id": home_id,
        "community": community,
        "title": f"Test {home_type} {home_id}",
        "type": home_type,
        "available": True,
        "usd": usd,
        "omr": usd // 2,
        "price_from": bool(lots),
        "card_image": f"https://example.test/{home_id}.webp",
        "project": f"Project {home_id.upper()}",
        "area": area,
        "garden": garden,
        "keys_months": 12,
        "bedrooms": [2, 2],
    }
    if lots:
        home["variants"] = [{"label": label, "usd": price, "omr": price // 2} for label, price in lots]
    home.update(extra)
    return home


def stock_of(*records):
    return {"price_date": timezone.localdate().isoformat(), "homes": list(records)}


TYPE_LOTS = [("170 m² garden", 300000), ("150 m² garden", 310000), ("160 m² garden", 305000)]


def v3_script():
    """The test script with the v3 shape: by_entry on bridge / why / pay,
    phrases, single_type_caption."""
    script = load("warmup_script.json")
    script["phrases"] = {"manager_north": "TEST MANAGER N", "manager_south": "TEST MANAGER S"}
    script["carousel"]["single_type_caption"] = (
        "TEST TYPE {n} homes: *{title} - {resort_short}*\n{bua}{garden_range} · {handover_short}\n*{price_from}${usd} (OMR {omr})*"
    )
    script["carousel"]["price_from_word"] = "From "
    nodes = script["nodes"]
    topics = [{"title": "TEST Topic A", "go": "why"}, {"title": "TEST Topic B", "go": "pay"}]
    nodes["bridge"]["text"] = "TEST BRIDGE HOME"
    nodes["bridge"]["buttons"] = topics + [{"title": "TEST Compare", "go": "coasts"}]
    nodes["bridge"]["by_entry"] = {
        NORTH: {"text": "TEST BRIDGE N with {manager_north}", "buttons": topics + [{"title": "TEST Call", "go": "@call"}]},
        SOUTH: {"text": "TEST BRIDGE S with {manager_south}", "buttons": topics + [{"title": "TEST Call", "go": "@call"}]},
    }
    nodes["why"]["buttons"] = [
        {"title": "Choose call time", "go": "@call"},
        {"title": "TEST Topic B", "go": "pay"},
        {"title": "Not ready yet", "go": "notready"},
    ]
    nodes["why"]["by_entry"] = {SOUTH: {"text": "TEST WHY S"}}
    # pay without its own "Not ready yet": the freed place shows.
    nodes["pay"]["buttons"] = [{"title": "Choose call time", "go": "@call"}, {"title": "TEST Topic A", "go": "why"}]
    nodes["pay"]["by_entry"] = {NORTH: {"text": "TEST PAY N"}, SOUTH: {"text": "TEST PAY S"}}
    nodes["plan"]["by_entry"] = {SOUTH: {"text": "TEST PLAN S {title}: {bua}{garden_or_plot}."}}
    for node_id in ("plan", "plan_missing"):
        for button in nodes[node_id]["buttons"]:
            if button["go"] == "pay":
                button["title"] = "TEST Topic B"
    return script


@pytest.fixture()
def v3(w):
    w.flow.warmup_script = v3_script()
    w.flow.save()
    return w


def titles(payload):
    return [b["reply"]["title"] for b in payload["interactive"]["action"]["buttons"]]


def ids_of(payload):
    return [b["reply"]["id"] for b in payload["interactive"]["action"]["buttons"]]


def set_stock(ns, stock):
    ns.flow.warmup_homes = stock
    ns.flow.save()


# ------------------------------------------------------------------ scenario


@pytest.mark.parametrize(
    "payload, entry",
    [({"community_slug": NORTH}, NORTH), ({"community_slug": f" {SOUTH} "}, SOUTH), ({"community_slug": ""}, ""),
     ({}, ""), (None, ""), ({"community_slug": None}, "")],
)
def test_entry_is_the_quiz_page(payload, entry):
    assert scenario.entry(payload) == entry


def test_resolve_takes_the_entry_variant_over_the_node():
    script = v3_script()
    bridge = scenario.nodes(script)["bridge"]
    north = scenario.resolve(bridge, NORTH)
    assert north["text"].startswith("TEST BRIDGE N") and north["buttons"][2]["go"] == "@call"
    assert "by_entry" not in north
    home = scenario.resolve(bridge, "")
    assert home["text"] == "TEST BRIDGE HOME" and home["buttons"][2]["go"] == "coasts"
    assert scenario.resolve(bridge, "unknown-page") == home
    # A variant with the text only keeps the node's buttons.
    why = scenario.entry_nodes(script, SOUTH)["why"]
    assert why["text"] == "TEST WHY S" and why["buttons"] == scenario.nodes(script)["why"]["buttons"]


def test_topics_by_entry():
    script = v3_script()
    assert scenario.topics(script) == [
        ("why", "TEST Topic A"), ("pay", "TEST Topic B"), ("coasts", "TEST Compare"),
    ]
    for entry in (NORTH, SOUTH):
        assert scenario.topics(script, entry) == [("why", "TEST Topic A"), ("pay", "TEST Topic B")]


def test_the_comparison_is_reachable_only_from_the_home_page():
    script = v3_script()
    assert "coasts" in scenario.reachable_nodes(script, "")
    for entry in (NORTH, SOUTH):
        reachable = scenario.reachable_nodes(script, entry)
        assert "coasts" not in reachable
        assert {"bridge", "why", "pay", "notready", "plan", "plan_missing", "call_fallback"} <= reachable


def test_v3_script_is_valid():
    assert scenario.validate(v3_script()) == []


@pytest.mark.parametrize(
    "change, error",
    [
        (lambda n: n["bridge"]["by_entry"][NORTH]["buttons"].__setitem__(2, {"title": "x" * 21, "go": "@call"}),
         "nodes.bridge.by_entry.hawana-salalah.buttons[2]: button title"),
        (lambda n: n["bridge"]["by_entry"][NORTH]["buttons"].__setitem__(2, {"title": "Go", "go": "@nowhere"}),
         "nodes.bridge.by_entry.hawana-salalah.buttons[2]: unknown action @nowhere"),
        (lambda n: n["bridge"]["by_entry"][NORTH]["buttons"].__setitem__(2, {"title": "Go", "go": "missing"}),
         "go to a missing node 'missing'"),
        (lambda n: n["bridge"]["by_entry"][NORTH]["buttons"].append({"title": "Four", "go": "@call"}),
         "nodes.bridge.by_entry.hawana-salalah.buttons: 4 buttons, max 3"),
        (lambda n: n["bridge"]["by_entry"][NORTH]["buttons"].__setitem__(2, {"title": "TEST Topic A", "go": "@call"}),
         "nodes.bridge.by_entry.hawana-salalah.buttons: duplicate titles"),
        (lambda n: n["why"]["by_entry"][SOUTH].__setitem__("text", "x" * 1025),
         "nodes.why.by_entry.jebel-sifah.text: 1025 chars, max 1024"),
        (lambda n: n["why"]["by_entry"][SOUTH].__setitem__("text", "{manager_east}"),
         "nodes.why.by_entry.jebel-sifah.text: unknown placeholder(s) {manager_east}"),
        (lambda n: n["why"]["by_entry"][SOUTH].__setitem__("text", ""), "nodes.why.by_entry.jebel-sifah.text: empty"),
        (lambda n: n["why"]["by_entry"][SOUTH].__setitem__("flow_cta", "Pick"),
         "nodes.why.by_entry.jebel-sifah: only text, buttons may differ, not flow_cta"),
        (lambda n: n["why"]["by_entry"].__setitem__("Bad Slug", {"text": "x"}), "nodes.why.by_entry.Bad Slug: not a community_slug"),
        (lambda n: n["why"]["by_entry"].__setitem__(NORTH, "text"), "nodes.why.by_entry.hawana-salalah: must be an object"),
        (lambda n: n["why"].__setitem__("by_entry", ["x"]), "nodes.why.by_entry: must map"),
    ],
)
def test_validator_checks_every_entry_variant(change, error):
    script = v3_script()
    change(script["nodes"])
    errors = scenario.validate(script)
    assert any(error in e for e in errors), errors


def test_a_variant_of_the_base_text_is_not_checked_against_the_others_placeholders():
    script = v3_script()
    # A phrase is a valid placeholder in any node text; without phrases it is unknown.
    script["nodes"]["notready"]["text"] = "TEST {manager_north}"
    assert scenario.validate(script) == []
    del script["phrases"]
    assert any("unknown placeholder(s) {manager_north}" in e for e in scenario.validate(script))


@pytest.mark.parametrize(
    "phrases, error",
    [
        ({"tz": "x"}, "phrases.tz: taken by a built-in placeholder"),
        ({"usd_x": "x"}, "phrases.usd_x: not a usable placeholder name"),
        ({"Bad-Name": "x"}, "phrases.Bad-Name: not a usable placeholder name"),
        ({"who": ""}, "phrases.who: must be a non-empty text"),
        ({"who": "{tz}"}, "phrases.who: at most 200 chars, no placeholders"),
        ({"who": "x" * 201}, "phrases.who: at most 200 chars, no placeholders"),
        (["x"], "phrases: must map"),
    ],
)
def test_validator_checks_the_phrases(phrases, error):
    script = v3_script()
    script["phrases"] = phrases
    errors = scenario.validate(script)
    assert any(error in e for e in errors), errors


def test_single_type_caption_placeholders_are_checked():
    script = v3_script()
    script["carousel"]["single_type_caption"] = "{n} {garden_range} {other_resort}"
    assert any("carousel.single_type_caption: unknown placeholder(s) {other_resort}" in e for e in scenario.validate(script))


def test_stock_placeholders_of_a_variant_are_checked_against_the_stock():
    script = v3_script()
    script["nodes"]["pay"]["by_entry"][SOUTH]["text"] = "From ${usd_gone_home}"
    stock = stock_of(record("n-1", NORTH, "villa", 400000))
    assert homes.stock_placeholder_problems(script, stock) == [
        "nodes.pay.by_entry.jebel-sifah: {usd_gone_home} is not in the stock"
    ]


# ------------------------------------------------------------- dialogue: nodes


def test_the_bridge_by_entry_with_the_scripts_phrase(v3):
    north = dialogue_for(v3.flow, dict(NORTH_LEAD))
    assert warmup.bridge(north.id) == warmup.SENT
    assert body_of(last(v3.bot)) == "TEST BRIDGE N with TEST MANAGER N"
    assert titles(last(v3.bot)) == ["TEST Topic A", "TEST Topic B", "TEST Call"]
    assert ids_of(last(v3.bot)) == ["waq:go:why", "waq:go:pay", "waq:go:@call"]
    south = dialogue_for(v3.flow, dict(SOUTH_LEAD), phone=CUSTOMER_2)
    warmup.bridge(south.id)
    assert body_of(last(v3.bot)) == "TEST BRIDGE S with TEST MANAGER S"
    home = dialogue_for(v3.flow, dict(HOME_LEAD), phone="+15550100003")
    warmup.bridge(home.id)
    assert body_of(last(v3.bot)) == "TEST BRIDGE HOME"
    assert titles(last(v3.bot)) == ["TEST Topic A", "TEST Topic B", "TEST Compare"]
    # The bridge's call button books like any @call.
    warmup.process(north.id, interactive_tap("waq:go:@call", "TEST Call", "wamid.C"))
    assert body_of(last(v3.bot)).startswith("TEST CALL_FALLBACK")


def test_why_and_pay_by_entry(v3):
    south = dialogue_for(v3.flow, dict(SOUTH_LEAD))
    warmup.process(south.id, interactive_tap("waq:go:why", "TEST Topic A", "wamid.1"))
    assert body_of(last(v3.bot)) == "TEST WHY S"
    warmup.process(south.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.2"))
    assert body_of(last(v3.bot)) == "TEST PAY S"
    north = dialogue_for(v3.flow, dict(NORTH_LEAD), phone=CUSTOMER_2)
    warmup.process(north.id, interactive_tap("waq:go:why", "TEST Topic A", "wamid.3"))
    assert body_of(last(v3.bot)) == "TEST WHY"  # the node's own text: no variant for this entry
    warmup.process(north.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.4"))
    assert body_of(last(v3.bot)) == "TEST PAY N"
    home = dialogue_for(v3.flow, dict(HOME_LEAD), phone="+15550100003")
    warmup.process(home.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.5"))
    assert body_of(last(v3.bot)) == "TEST PAY"


def test_a_read_topic_never_yields_to_the_comparison_for_a_resorts_lead(v3):
    north = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.process(north.id, interactive_tap("waq:go:why", "TEST Topic A", "wamid.1"))
    assert titles(last(v3.bot)) == ["Choose call time", "TEST Topic B", "Not ready yet"]
    warmup.process(north.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.2"))
    # pay offers "TEST Topic A" - read, no unread topic: "Not ready yet" in its place.
    assert titles(last(v3.bot)) == ["Choose call time", "Not ready yet"]
    assert ids_of(last(v3.bot)) == ["waq:go:@call", "waq:go:notready"]
    # Typed, the replacement's title is its tap.
    assert warmup.process(north.id, text_message("not ready yet", "wamid.3")) == warmup.SENT
    assert body_of(last(v3.bot)) == "TEST NOTREADY"
    # A node that already has "Not ready yet" just loses the read topic (no twin).
    warmup.process(north.id, interactive_tap("waq:go:why", "TEST Topic A", "wamid.4"))
    assert titles(last(v3.bot)) == ["Choose call time", "Not ready yet"]
    # The plan after both topics: the call button stays.
    warmup.process(north.id, interactive_tap("waq:pdf:salalah-06~0", "PDF & floor plan", "wamid.5"))
    assert titles(last(v3.bot)) == ["Choose call time", "Not ready yet"]


def test_a_read_topic_still_yields_to_the_comparison_for_a_home_page_lead(v3):
    home = dialogue_for(v3.flow, dict(HOME_LEAD))
    warmup.process(home.id, interactive_tap("waq:go:why", "TEST Topic A", "wamid.1"))
    warmup.process(home.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.2"))
    assert titles(last(v3.bot)) == ["Choose call time", "TEST Compare"]
    assert ids_of(last(v3.bot)) == ["waq:go:@call", "waq:go:coasts"]
    warmup.process(home.id, interactive_tap("waq:go:coasts", "TEST Compare", "wamid.3"))
    warmup.process(home.id, interactive_tap("waq:go:pay", "TEST Topic B", "wamid.4"))
    assert titles(last(v3.bot)) == ["Choose call time"]  # every topic read: dropped, as before


def test_a_resorts_lead_never_gets_the_other_resort(v3):
    north = dialogue_for(v3.flow, dict(NORTH_LEAD), communities_shown=[NORTH], homes_shown=["salalah-06"])
    # The comparison node, if it were ever sent, offers no "other coast".
    coasts = scenario.entry_nodes(v3.flow.warmup_script, NORTH)["coasts"]
    buttons = warmup._reply_buttons("coasts", coasts, north, v3.flow.warmup_script, NORTH)
    assert [b["id"] for b in buttons] == ["waq:go:@call", "waq:go:notready"]
    # An old "other coast" tap: no cards of the other resort, a person is told.
    sent = len(payloads(v3.bot))
    warmup.process(north.id, interactive_tap("waq:go:@other_coast", "Show other coast", "wamid.2"))
    assert len(payloads(v3.bot)) == sent + 1
    assert body_of(last(v3.bot)) == "TEST HOLDING"
    assert any(warmup.NOTICE_OTHER_COAST_HIDDEN in text for _, kind, text in v3.notified if kind == notify.KIND_WARMUP)
    north.refresh_from_db()
    assert north.communities_shown == [NORTH]


@pytest.mark.parametrize("how", ["tap", "typed"])
def test_an_old_compare_button_never_sends_the_comparison_to_a_resorts_lead(v3, how):
    """A dialogue started on v2: its bridge offered "Compare the resorts"
    (waq:go:coasts) to every lead. For a resort's lead, tapped or typed, it
    gets holding and a person is told; the comparison is not sent."""
    for lead, phone in ((NORTH_LEAD, None), (SOUTH_LEAD, CUSTOMER_2)):
        dialogue = dialogue_for(v3.flow, dict(lead), **({"phone": phone} if phone else {}))
        WaqDialogue.objects.filter(pk=dialogue.pk).update(
            last_buttons=[{"id": "waq:go:coasts", "title": "Old compare", "node": "bridge"}]
        )
        before = len(v3.notified)
        message = (
            interactive_tap("waq:go:coasts", "Old compare", f"wamid.{phone}")
            if how == "tap"
            else text_message(" old COMPARE ", f"wamid.{phone}")
        )
        assert warmup.process(dialogue.id, message) == warmup.SENT
        assert body_of(last(v3.bot)) == "TEST HOLDING"
        assert "TEST COASTS" not in [body_of(p) for p in payloads(v3.bot)]
        assert any(
            warmup.NOTICE_OTHER_COAST_HIDDEN in text for _, kind, text in v3.notified[before:] if kind == notify.KIND_WARMUP
        )
        dialogue.refresh_from_db()
        assert dialogue.last_node == "holding" and "coasts" not in (dialogue.seen_nodes or [])
    # The home page's lead still gets it.
    home = dialogue_for(v3.flow, dict(HOME_LEAD), phone="+15550100003")
    warmup.process(home.id, interactive_tap("waq:go:coasts", "Old compare", "wamid.H"))
    assert body_of(last(v3.bot)) == "TEST COASTS"


# -------------------------------------------------- picking: the entry's resort


def test_closest_homes_come_from_the_entrys_resort_only():
    stock = stock_of(
        record("n-1", NORTH, "chalet", 200000), record("n-2", NORTH, "twin villa", 250000),
        record("s-1", SOUTH, "villa", 300000),
    )
    cards, exact = homes.pick_with_match(stock, dict(NORTH_LEAD))  # no villa in the north
    assert exact is False and {c.community for c in cards} == {NORTH}
    cards, exact = homes.pick_with_match(stock, {**NORTH_LEAD, "bedrooms": "4"})
    assert exact is False and {c.community for c in cards} == {NORTH}
    cards, exact = homes.pick_with_match(stock, {**NORTH_LEAD, "property_type": "Unknown", "timing": "Ready now"})
    assert {c.community for c in cards} <= {NORTH}


def test_no_home_at_the_entrys_resort_gives_no_cards():
    stock = stock_of(record("s-1", SOUTH, "villa", 300000), record("s-2", SOUTH, "apartment", 150000))
    for payload in (NORTH_LEAD, {**NORTH_LEAD, "property_type": ""}, {**NORTH_LEAD, "bedrooms": "2"}):
        assert homes.pick_with_match(stock, dict(payload))[0] == []
    # The home page's lead gets them.
    assert homes.pick_with_match(stock, dict(HOME_LEAD))[0]


def test_a_site_card_house_of_the_other_resort_is_not_taken_for_a_resorts_lead():
    stock = stock_of(record("n-1", NORTH, "villa", 400000), record("s-1", SOUTH, "villa", 300000))
    house = stock["homes"][1]["title"]
    cards, _exact = homes.pick_with_match(stock, {**NORTH_LEAD, "house_name": house})
    assert [c.card_id for c in cards] == ["n-1"]
    cards, _exact = homes.pick_with_match(stock, {**NORTH_LEAD, "house_name": house, "bedrooms": "2"})
    assert {c.community for c in cards} == {NORTH}
    # The home page's lead: that house first.
    cards, exact = homes.pick_with_match(stock, {**HOME_LEAD, "house_name": house})
    assert exact and cards[0].card_id == "s-1"


def test_start_with_no_home_at_the_entrys_resort_falls_back_to_a_person(v3):
    set_stock(v3, stock_of(record("s-1", SOUTH, "villa", 300000), record("s-2", SOUTH, "apartment", 150000)))
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    assert warmup.start(dialogue.id) == "fallback"
    assert [body_of(p) for p in payloads(v3.bot)] == ["FLOW-QUAL"]
    assert state(dialogue) == WaqDialogue.STATE_FALLBACK
    assert f"AI: карусель не собрана: {homes.PROBLEM_NO_HOMES}" in comments_of(v3.bot)


# ---------------------------------------------- one home type with several lots


def type_stock(lots=TYPE_LOTS, **extra):
    return stock_of(
        record("n-type", NORTH, "villa", min(p for _l, p in lots) if lots else 300000, lots=lots, **extra),
        record("n-other", NORTH, "chalet", 200000),
        record("s-1", SOUTH, "apartment", 150000),
    )


def test_one_type_with_several_lots_is_one_from_card():
    stock = type_stock()
    cards, exact = homes.pick_with_match(stock, dict(NORTH_LEAD), type_cards=True)
    assert exact and [c.card_id for c in cards] == ["n-type"]
    card = cards[0]
    assert card.variant is None and not card.exact and card.usd == 300000 and card.omr == 150000
    # Without single_type_caption in the script: its lots, as before.
    cards, _exact = homes.pick_with_match(stock, dict(NORTH_LEAD))
    assert [c.card_id for c in cards] == ["n-type~0", "n-type~2", "n-type~1"]


def lots_of(*rows):
    """Lots with counts: (label, usd, count or None)."""
    lots = []
    for label, usd, count in rows:
        lot = {"label": label, "usd": usd, "omr": usd // 2}
        if count is not None:
            lot["count"] = count
        lots.append(lot)
    return lots


@pytest.mark.parametrize(
    "variants, available_count, n",
    [
        ([("a", 100000, 1), ("b", 110000, 2), ("c", 120000, 1)], 4, 4),  # a lot row of two homes
        ([("a", 100000, None), ("b", 110000, None)], None, 2),  # no count: one home a row
        ([("a", 100000, 2)], 2, 2),  # one row, two homes
        ([("a", 100000, 1)], 5, 1),  # the priced rows decide, not available_count
        ([("a", 100000, 0), ("b", 110000, True), ("c", 120000, "3")], None, 3),  # not a count: 1
        ([("a", 100000, 2), ("b", 0, 5)], None, 2),  # a row without a price is no lot
        (None, 4, 4),  # no lots: available_count
        (None, None, 1),  # nothing known: one
        (None, 0, 1),
    ],
)
def test_homes_count_counts_homes_not_rows(variants, available_count, n):
    home = record("x", NORTH, "villa", 100000)
    if variants is not None:
        home["variants"] = lots_of(*variants)
    if available_count is not None:
        home["available_count"] = available_count
    assert homes.homes_count(home) == n


def test_homes_count_of_the_site_stock_is_its_available_count():
    for home in load("warmup_homes.json")["homes"]:
        if homes.valid_record(home) and isinstance(home.get("available_count"), int):
            assert homes.homes_count(home) == home["available_count"], home["id"]


def test_one_lot_row_of_two_homes_is_a_type_card(v3):
    stock = type_stock(lots=[("150 m² garden", 300000)])
    stock["homes"][0]["variants"][0]["count"] = 2
    set_stock(v3, stock)
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.start(dialogue.id)
    text = body_of(last(v3.bot))
    # One garden on every lot: the record's own garden (none here).
    assert text.startswith("TEST TYPE 2 homes: *Test villa n-type - Project N-TYPE*\n50 m² · Keys in 12 mo")
    assert ids_of(last(v3.bot)) == ["waq:pdf:n-type", "waq:book:n-type"]


def test_a_record_without_lots_but_several_homes_is_a_type_card(v3):
    stock = type_stock(lots=None)
    stock["homes"][0]["available_count"] = 3
    set_stock(v3, stock)
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.start(dialogue.id)
    assert body_of(last(v3.bot)).startswith("TEST TYPE 3 homes:")
    # One price for every home (a record not marked price_from): exact, no "From".
    assert body_of(last(v3.bot)).endswith("\n*$300,000 (OMR 150,000)*")
    assert ids_of(last(v3.bot)) == ["waq:pdf:n-type", "waq:book:n-type"]


def test_type_card_with_one_price_for_every_home_is_exact(v3):
    lots = [("150 m² garden", 300000), ("170 m² garden", 300000)]
    stock = type_stock(lots=lots)
    card = homes.type_card(stock["homes"][0])
    assert card.exact and card.usd == 300000
    assert homes.find_card(stock, "n-type").exact  # its plan and call buttons: exact too
    text, problem = homes.card_body(card, scenario.carousel(v3_script()))
    assert problem == "" and text.endswith("\n$300,000 (OMR 150,000) TEST")  # card_body_exact
    set_stock(v3, stock)
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.start(dialogue.id)
    body = body_of(last(v3.bot))
    assert body.startswith("TEST TYPE 2 homes:") and body.endswith("\n*$300,000 (OMR 150,000)*")
    assert "From" not in body
    # Different prices: "From", exactly as before.
    assert not homes.type_card(type_stock()["homes"][0]).exact


def test_one_priced_site_record_with_four_homes_is_an_exact_type_card(v3):
    """The site's chalet with one price and four homes (no lots, not
    price_from): a type card, "4 homes", the price without "From"."""
    stock = copy.deepcopy(v3.flow.warmup_homes)
    home = next(h for h in stock["homes"] if h["id"] == "salalah-02")
    assert homes.homes_count(home) == 4 and not home.get("price_from")
    for other in stock["homes"]:
        if other["community"] == NORTH and other["type"] == "chalet" and other["id"] != "salalah-02":
            other["available"] = False
    set_stock(v3, stock)
    dialogue = dialogue_for(v3.flow, {**NORTH_LEAD, "property_type": "Chalet"})
    warmup.start(dialogue.id)
    body = body_of(last(v3.bot))
    assert body.startswith("TEST TYPE 4 homes:") and body.endswith("\n*$299,996 (OMR 115,383)*")
    assert ids_of(last(v3.bot)) == ["waq:pdf:salalah-02", "waq:book:salalah-02"]


def test_plan_by_entry(v3, uploads):
    stock = stock_of(
        record("n-1", NORTH, "villa", 400000, plan_image="https://example.test/plan-n.webp"),
        record("s-1", SOUTH, "villa", 300000, plan_image="https://example.test/plan-s.webp"),
    )
    set_stock(v3, stock)
    south = dialogue_for(v3.flow, dict(SOUTH_LEAD))
    warmup.process(south.id, interactive_tap("waq:pdf:s-1", "PDF & floor plan", "wamid.S"))
    assert body_of(last(v3.bot)) == "TEST PLAN S Test villa s-1: 50 m²."
    assert ids_of(last(v3.bot)) == ["waq:go:@call", "waq:go:pay", "waq:go:notready"]  # the plan's own buttons
    north = dialogue_for(v3.flow, dict(NORTH_LEAD), phone=CUSTOMER_2)
    warmup.process(north.id, interactive_tap("waq:pdf:n-1", "PDF & floor plan", "wamid.N"))
    assert body_of(last(v3.bot)).startswith("TEST PLAN (Test villa n-1")


@pytest.mark.parametrize("zone, label", [("Asia/Muscat", "Oman TZ"), ("Asia/Dubai", "Dubai TZ"),
                                         ("Europe/London", "London TZ")])
def test_omans_zone_is_named_by_the_country(zone, label):
    script = load("warmup_script.json")
    assert warmup.tz_label(script, "+15550100001", {"client_timezone": zone}) == label


def test_an_omani_number_gets_oman_time():
    assert warmup.tz_label({"tz_label": "{city} time"}, "+96891234567") == "Oman time"


def test_type_fields_range_count_and_cheapest_lot():
    script = v3_script()
    carousel = scenario.carousel(script)
    stock = type_stock(lots=[("170 m² garden", 330000), ("150 m² garden", 310000), ("160.5 m² garden", 320000)])
    card = homes.type_card(stock["homes"][0])
    fields = homes.type_fields(card, carousel)
    assert fields["n"] == "3" and fields["garden_range"] == " + 150-170 m² garden"
    stock["homes"][0]["variants"][1]["count"] = 2
    assert homes.type_fields(card, carousel)["n"] == "4"
    assert fields["usd"] == "310,000" and fields["omr"] == "155,000"
    # The same garden on every lot, no labels, or labels not alike: the card's own garden.
    for labels in (("150 m² garden", "150 m² garden"), (None, None), ("150 m² garden", "Corner plot"),
                   ("150 m² garden", "160 m² roof")):
        lots = [(labels[0], 100000), (labels[1], 120000)]
        home = record("x", NORTH, "villa", 100000, lots=lots, garden="Record garden")
        assert len(homes.lot_cards(home)) == 2
        assert homes.type_fields(homes.type_card(home), carousel)["garden_range"] == " + Record garden"
    # No area: no " + " before the range.
    home = record("x", NORTH, "villa", 100000, lots=[("150 m² garden", 100000), ("170 m² garden", 120000)], area="")
    assert homes.type_fields(homes.type_card(home), carousel)["garden_range"] == "150-170 m² garden"


def test_start_sends_the_type_card_with_single_type_caption_and_its_buttons_work(v3):
    set_stock(v3, type_stock())
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    assert warmup.start(dialogue.id) == "started"
    message = last(v3.bot)
    assert message["interactive"]["type"] == "button"
    title = "Test villa n-type"
    assert body_of(message) == (
        f"TEST TYPE 3 homes: *{title} - Project N-TYPE*\n50 m² + 150-170 m² garden · Keys in 12 mo\n"
        "*From $300,000 (OMR 150,000)*"
    )
    assert ids_of(message) == ["waq:pdf:n-type", "waq:book:n-type"]
    dialogue.refresh_from_db()
    assert dialogue.homes_shown == ["n-type"] and dialogue.communities_shown == [NORTH]
    # Plan: the record (no file in this stock: plan_missing) with its "from" price.
    warmup.process(dialogue.id, interactive_tap("waq:pdf:n-type", "PDF & floor plan", "wamid.P"))
    assert body_of(last(v3.bot)).startswith(f"TEST PLAN_MISSING *{title} (Project N-TYPE)* - *$300,000")
    # Book a call on it: the card is kept for the booking.
    assert warmup.process(dialogue.id, interactive_tap("waq:book:n-type", "Book a call", "wamid.B")) == "sent"
    assert body_of(last(v3.bot)).startswith(f"TEST CARD_CALL_FALLBACK {title} · Project N-TYPE")
    dialogue.refresh_from_db()
    assert dialogue.book_card_id == "n-type"
    warmup.process(dialogue.id, interactive_tap("waq:go:@slot:0", "Tomorrow morning", "wamid.S"))
    dialogue.refresh_from_db()
    assert dialogue.state == WaqDialogue.STATE_BOOKED and dialogue.booking["home"] == title


def test_typed_title_of_a_type_cards_button_is_its_tap(v3):
    set_stock(v3, type_stock())
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.start(dialogue.id)
    assert warmup.process(dialogue.id, text_message("book a call", "wamid.T")) == "sent"
    dialogue.refresh_from_db()
    assert dialogue.book_card_id == "n-type"


def test_one_lot_keeps_single_caption(v3):
    set_stock(v3, type_stock(lots=[("150 m² garden", 300000)]))
    dialogue = dialogue_for(v3.flow, dict(NORTH_LEAD))
    warmup.start(dialogue.id)
    text = body_of(last(v3.bot))
    assert text.startswith("TEST SINGLE:") and "TEST TYPE" not in text
    assert ids_of(last(v3.bot)) == ["waq:pdf:n-type~0", "waq:book:n-type~0"]
    # No lots at all: the record, single_caption.
    set_stock(v3, type_stock(lots=None))
    other = dialogue_for(v3.flow, dict(NORTH_LEAD), phone=CUSTOMER_2)
    warmup.start(other.id)
    assert body_of(last(v3.bot)).startswith("TEST SINGLE:")
    assert ids_of(last(v3.bot)) == ["waq:pdf:n-type", "waq:book:n-type"]


def test_several_types_stay_a_carousel_and_the_closest_one_keeps_its_caption(v3):
    set_stock(v3, type_stock())
    dialogue = dialogue_for(v3.flow, {**NORTH_LEAD, "property_type": "Unknown"})
    warmup.start(dialogue.id)
    assert last(v3.bot)["interactive"]["type"] == "carousel"
    # The closest (no exact match) single type card: not "matches", the closest caption.
    stock = type_stock()
    stock["homes"] = stock["homes"][:1] + stock["homes"][2:]
    set_stock(v3, stock)
    other = dialogue_for(v3.flow, {**NORTH_LEAD, "property_type": "Chalet"}, phone=CUSTOMER_2)
    warmup.start(other.id)
    assert body_of(last(v3.bot)).startswith("TEST CLOSEST CAPTION")


# ----------------------------------------------------------------- dry run


def test_dryrun_by_entry(tmp_path):
    script_path = tmp_path / "script.json"
    script_path.write_text(json.dumps(v3_script()), encoding="utf-8")
    stock_path = tmp_path / "stock.json"
    stock_path.write_text(json.dumps(type_stock()), encoding="utf-8")
    leads_path = tmp_path / "leads.json"
    leads = [
        {"deal_id": 1, "payload": {**NORTH_LEAD, "phone_cc": "+44"}},
        {"deal_id": 2, "payload": {**HOME_LEAD, "property_type": "Unknown", "phone_cc": "+44"}},
        {"deal_id": 3, "payload": {**NORTH_LEAD, "property_type": "Apartment", "phone_cc": "+44"}},
    ]
    leads_path.write_text(json.dumps({"leads": leads}), encoding="utf-8")
    out = tmp_path / "out"
    call_command(
        "waq_warmup_dryrun", "--campaign", "90000000009", "--payload", str(leads_path), "--script", str(script_path),
        "--homes", str(stock_path), "--out", str(out), stdout=open("/dev/null", "w"),
    )
    north = json.loads((out / "1.json").read_text(encoding="utf-8"))
    assert north["entry"] == NORTH and north["problems"] == []
    assert north["carousel"]["kind"] == "single" and north["carousel"]["message"]["readable"].startswith("TEST TYPE 3")
    assert north["other_coast"] == {"community": None, "hidden": "lead from a resort's page"}
    assert north["nodes"]["coasts"]["reachable"] is False and north["nodes"]["bridge"]["reachable"] is True
    assert north["bridge"]["message"]["readable"].startswith("TEST BRIDGE N with TEST MANAGER N")
    assert "coasts after the carousel" not in north["buttons_after"]
    assert north["buttons_after"]["plan after every topic"] == ["Choose call time", "Not ready yet"]
    home = json.loads((out / "2.json").read_text(encoding="utf-8"))
    assert home["entry"] == "" and home["nodes"]["coasts"]["reachable"] is True
    assert home["other_coast"]["community"] is not None
    # Nothing of this resort for the answer: the closest of the resort, never the other one.
    closest = json.loads((out / "3.json").read_text(encoding="utf-8"))
    assert {c["id"] for c in closest["carousel"]["cards"]} == {"n-type", "n-other"}
    summary = (out / "summary.md").read_text(encoding="utf-8")
    assert "entry: hawana-salalah; nodes not reachable for it: coasts" in summary


def test_load_shows_a_phrases_change(tmp_path):
    from io import StringIO

    from .conftest import make_flow

    make_flow(campaign_id="90000000010", warmup_script=load("warmup_script.json"))
    script_path = tmp_path / "script.json"
    script = load("warmup_script.json")
    script["phrases"] = {"who": "TEST WHO"}
    script_path.write_text(json.dumps(script), encoding="utf-8")
    out = StringIO()
    call_command("waq_warmup_load", "--campaign", "90000000010", "--script", str(script_path), stdout=out)
    assert "phrases changed" in out.getvalue()


def test_a_type_card_has_a_from_card_text_within_metas_limits():
    card = homes.type_card(type_stock()["homes"][0])
    text, problem = homes.card_body(card, scenario.carousel(v3_script()))
    assert problem == "" and text.startswith("Test villa n-type")
    assert "\nFrom $300,000 (OMR 150,000) TEST" in text
    # The shared test script is not changed by the v3 helpers.
    assert "single_type_caption" not in load("warmup_script.json")["carousel"]
