"""Warmup carousel: stock checks, picking on the 4 real PMax quiz answers, card
texts on the real stock and script, script validation, WaqFlow.clean()."""

import copy
import json
import os
from datetime import date
from pathlib import Path

import pytest
from django.core.exceptions import ValidationError

from separator.waq import homes, scenario

from .conftest import make_flow

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture()
def stock():
    return load("warmup_homes.json")


@pytest.fixture()
def script():
    return load("warmup_script.json")


def quiz(deal_id):
    return next(lead["payload"] for lead in load("warmup_leads.json")["leads"] if lead["deal_id"] == deal_id)


def ids(cards):
    return [card.card_id for card in cards]


# ------------------------------------------------------------ the 4 real leads


def test_1353_apartment_or_chalet_without_resort_takes_both_resorts(stock):
    cards = homes.pick(stock, quiz(1353))
    assert ids(cards) == [
        "sifah-heights",
        "sifah-solaris",
        "sifah-golf-lake",
        "salalah-01",
        "salalah-02",
        "salalah-04",
    ]
    assert {card.home["type"] for card in cards} == {"apartment", "chalet"}


def test_1361_sifah_unknown_type_one_card_per_record(stock):
    cards = homes.pick(stock, quiz(1361))
    assert ids(cards) == ["sifah-heights", "sifah-solaris", "sifah-golf-lake", "sifah-olive-farms", "sifah-raya"]
    assert all(not card.exact for card in cards)  # every Sifah record is "from"


def test_1365_salalah_villa_is_the_villas_one_card_per_home_type(stock):
    """10.12: "Villa" is not a twin villa (the Salalah quiz asks them apart);
    one card per home type, so seven lots of one type no longer fill the carousel."""
    cards, exact = homes.pick_with_match(stock, quiz(1365))
    assert exact and ids(cards) == ["salalah-06", "salalah-08", "salalah-09"]
    assert all(card.variant is None for card in cards)
    assert not cards[0].exact and cards[0].usd == 605652  # "from" the cheapest lot


def test_1367_sifah_villa_is_raya_only(stock):
    cards, exact = homes.pick_with_match(stock, quiz(1367))
    assert exact and ids(cards) == ["sifah-raya"]


def test_one_home_type_shows_its_lots_at_most_three(stock):
    cards, exact = homes.pick_with_match(stock, {"community_slug": "hawana-salalah", "property_type": "Twin villa"})
    assert exact and ids(cards) == ["salalah-10~0", "salalah-10~1", "salalah-10~2"]
    assert [card.label for card in cards] == ["190 m² garden", "196 m² garden", "189 m² garden"]


# Every answer the three quizzes can send (site, 10.12.2026): resort x type.
QUIZ_ANSWERS = [
    # Salalah quiz
    ("hawana-salalah", "Chalet", ["salalah-01", "salalah-02", "salalah-04"], True),
    ("hawana-salalah", "Twin villa", ["salalah-10~0", "salalah-10~1", "salalah-10~2"], True),
    ("hawana-salalah", "Villa", ["salalah-06", "salalah-08", "salalah-09"], True),
    ("hawana-salalah", "Unknown", ["salalah-01", "salalah-10", "salalah-02", "salalah-04", "salalah-06",
                                   "salalah-08", "salalah-09"], True),
    # Sifah quiz
    ("jebel-sifah", "Apartment", ["sifah-heights", "sifah-solaris", "sifah-golf-lake"], True),
    ("jebel-sifah", "Villa", ["sifah-raya"], True),
    ("jebel-sifah", "Detached home", ["sifah-olive-farms"], True),
    ("jebel-sifah", "Unknown", ["sifah-heights", "sifah-solaris", "sifah-golf-lake", "sifah-olive-farms",
                                "sifah-raya"], True),
    # Home page: a resort, then that resort's types (as above); "not sure": both resorts
    ("", "Apartment or chalet", ["sifah-heights", "sifah-solaris", "sifah-golf-lake", "salalah-01", "salalah-02",
                                 "salalah-04"], True),
    ("", "Villa", ["sifah-raya", "salalah-06", "salalah-08", "salalah-09"], True),
    ("", "Home with a walled plot", ["sifah-olive-farms"], True),
    ("", "Unknown", None, True),
    # Answers no quiz sends for that resort: the whole resort, as the closest
    ("jebel-sifah", "Chalet", ["sifah-heights", "sifah-solaris", "sifah-golf-lake", "sifah-olive-farms",
                               "sifah-raya"], False),
    ("hawana-salalah", "Detached home", ["salalah-01", "salalah-10", "salalah-02", "salalah-04", "salalah-06",
                                         "salalah-08", "salalah-09"], False),
]


@pytest.mark.parametrize("community, answer, expected, exact", QUIZ_ANSWERS)
def test_every_quiz_answer(stock, script, community, answer, expected, exact):
    cards, is_exact = homes.pick_with_match(stock, {"community_slug": community, "property_type": answer})
    assert is_exact is exact
    if expected is not None:
        assert ids(cards) == expected
    wanted = homes.wanted_types(answer)
    if exact and wanted:
        assert {card.home["type"] for card in cards} <= wanted
    for card in cards:
        text, problem = homes.card_body(card, scenario.carousel(script))
        assert problem == "" and len(text) <= 160


@pytest.mark.parametrize(
    "answer, types",
    [
        ("Villa", {"villa"}), ("Twin villa", {"twin villa"}), ("Detached home", {"detached home"}),
        ("Detached home with plot", {"detached home"}), ("Home with a walled plot", {"detached home"}),
        ("Apartment or chalet", {"apartment", "chalet"}), ("Townhouse", {"twin villa"}),
        ("  twin   VILLA ", {"twin villa"}), ("Villa or twin villa", {"villa", "twin villa"}),
        ("Unknown", None), ("Not sure yet", None), ("", None), ("Penthouse", None),
    ],
)
def test_wanted_types(answer, types):
    assert homes.wanted_types(answer) == types


@pytest.mark.parametrize("deal_id", [1353, 1361, 1365, 1367])
def test_real_cards_of_every_lead_fit_meta_limits(stock, script, deal_id):
    carousel = scenario.carousel(script)
    for card in homes.pick(stock, quiz(deal_id), scenario.max_cards(script)):
        text, problem = homes.card_body(card, carousel)
        assert problem == ""
        assert len(text) <= 160 and text.count("\n") <= 2
        assert "{" not in text and "  " not in text
        for line in text.split("\n"):
            assert not line.startswith("·") and not line.endswith("·")


def test_test_script_is_valid(script):
    assert scenario.validate(script) == []


REAL_DIR = os.environ.get("WAQ_WARMUP_REAL_DIR", "")


@pytest.mark.skipif(not REAL_DIR, reason="WAQ_WARMUP_REAL_DIR is not set (the real script is not in the public repo)")
def test_real_script_and_stock_from_disk():
    """The production script and site stock (kept outside the repository):
    the script is valid and every card of the 4 real quiz answers fits Meta."""
    real = Path(REAL_DIR)
    script = json.loads((real / "warmup-script.json").read_text(encoding="utf-8"))
    stock = json.loads((real / "homes-2026-12-07.json").read_text(encoding="utf-8"))
    assert scenario.validate(script) == []
    assert homes.validate_stock(stock) == []
    carousel = scenario.carousel(script)
    for deal_id in (1353, 1361, 1365, 1367):
        cards = homes.pick(stock, quiz(deal_id), scenario.max_cards(script))
        assert cards
        for card in cards:
            text, problem = homes.card_body(card, carousel)
            assert problem == "", problem
            assert len(text) <= 160 and text.count("\n") <= 2


def test_apartment_without_area_reads_ready_now(stock, script):
    card = homes.find_card(stock, "sifah-heights")
    text, problem = homes.card_body(card, scenario.carousel(script))
    assert problem == ""
    assert text.split("\n")[1] == "Ready now"


# ----------------------------------------------------- bedrooms and timing


def what_if(deal_id):
    leads = load("warmup_leads_what_if.json")["leads"]
    return next(lead["payload"] for lead in leads if lead["deal_id"] == deal_id)


def test_four_bedrooms_in_salalah_are_exact(stock):
    cards, exact = homes.pick_with_match(stock, what_if(91365))
    assert exact and ids(cards) == ["salalah-08", "salalah-09"]


def test_villa_ready_now_in_sifah_has_no_exact_match_closest_of_the_same_resort(stock):
    cards, exact = homes.pick_with_match(stock, what_if(91367))
    assert exact is False
    # Fewest misses (one each): the villa asked for first, then the ready
    # apartments that keep the timing; never Salalah.
    assert ids(cards) == ["sifah-raya", "sifah-heights", "sifah-golf-lake"]


def test_apartment_ready_now_in_sifah_is_exact(stock):
    cards, exact = homes.pick_with_match(stock, what_if(91368))
    assert exact and ids(cards) == ["sifah-heights", "sifah-golf-lake"]


@pytest.mark.parametrize("deal_id", [1353, 1361, 1365, 1367])
@pytest.mark.parametrize("unset", [{}, {"bedrooms": "Doesn't matter", "timing": "Flexible"},
                                   {"bedrooms": "__any__", "timing": ""}, {"bedrooms": "Any"}])
def test_without_bedrooms_and_timing_nothing_changes(stock, deal_id, unset):
    base = quiz(deal_id)
    cards, exact = homes.pick_with_match(stock, {**base, **unset})
    plain, plain_exact = homes._pick(stock, base, 10)
    assert exact and plain_exact and ids(cards) == ids(plain)


@pytest.mark.parametrize(
    "answer, beds",
    [("4", 4), ("4 bedrooms", 4), ("Studio", 0), ("Doesn't matter", None), ("Doesn\u2019t matter", None),
     ("", None), ("__any__", None), ("lots", None)],
)
def test_bedrooms_answers(answer, beds):
    assert homes.wanted_bedrooms({"bedrooms": answer}) == beds


@pytest.mark.parametrize(
    "answer, months",
    [("Ready now", (0, 0)), ("Around two years", (13, 30)), ("Around three years", (31, 48)),
     ("Flexible", None), ("", None)],
)
def test_timing_answers(answer, months):
    assert homes.wanted_months({"timing": answer}) == months


def test_plan_fields_carry_the_lot_and_the_release_lines(stock, script):
    carousel = scenario.carousel(script)
    lot = homes.plan_fields(homes.find_card(stock, "salalah-06~1"), carousel)
    assert lot["garden_or_plot"] == " + 425 m² garden" and lot["usd"] == "625,443"
    assert lot["release_line"] == "" and lot["release_detail"] == ""
    sifah = homes.plan_fields(homes.find_card(stock, "sifah-heights"), carousel)
    assert sifah["release_line"].startswith("A completed home") and sifah["release_detail"]



def test_plan_fields_price_from_word_only_before_a_from_price(stock, script):
    carousel = dict(scenario.carousel(script), price_from_word="From ")
    lot = homes.plan_fields(homes.find_card(stock, "salalah-06~1"), carousel)
    assert lot["price_from"] == ""  # a lot: exact price
    release = homes.plan_fields(homes.find_card(stock, "sifah-heights"), carousel)
    assert release["price_from"] == "From "
    no_word = homes.plan_fields(homes.find_card(stock, "sifah-heights"), scenario.carousel(script))
    assert no_word["price_from"] == ""
    text = scenario.render("{price_from}*${usd}*", lot)
    assert text == "*$625,443*"


def test_price_from_word_is_checked(script):
    bad = copy.deepcopy(script)
    bad["carousel"]["price_from_word"] = "From {usd} "
    assert any("price_from_word" in error for error in scenario.validate(bad))
    good = copy.deepcopy(script)
    good["carousel"]["price_from_word"] = "From "
    assert not any("price_from_word" in error for error in scenario.validate(good))

def test_tidy_node_text():
    text = "A (T - 79 m², Keys).\n \n\nEND\n\n\nMORE"
    assert scenario.tidy_node_text(text) == "A (T - 79 m², Keys).\n\nEND\n\nMORE"


# --------------------------------------------------------------- other rules


def test_nothing_set_gives_five_cheapest_of_each_resort(stock):
    cards = homes.pick(stock, {})
    assert len(cards) == 10
    by_resort = {}
    for card in cards:
        by_resort.setdefault(card.community, []).append(card.home_id)
    assert sorted(by_resort["hawana-salalah"]) == sorted(
        ["salalah-01", "salalah-10", "salalah-02", "salalah-04", "salalah-06"]
    )
    assert len(by_resort["jebel-sifah"]) == 5


def test_house_name_first_then_one_per_other_type_of_its_resort(stock):
    cards = homes.pick(stock, {"house_name": "four-bedroom VILLA with study", "community_slug": ""})
    assert cards[0].card_id == "salalah-08"
    rest = cards[1:]
    assert {card.home["type"] for card in rest} == {"chalet", "twin villa"}
    assert ids(rest) == ["salalah-01", "salalah-10"]  # the cheapest of each type


def test_sold_out_house_gives_similar_homes_of_its_resort_and_type(stock):
    cards = homes.pick(stock, {"house_name": "Two-bedroom garden chalet"})  # salalah-03, sold out
    assert ids(cards) == ["salalah-01", "salalah-02", "salalah-04"]


def test_waitlist_gives_similar_homes_without_the_house(stock):
    cards = homes.pick(stock, {"house_name": "One-bedroom lagoon chalet", "request": "waitlist"})
    assert ids(cards) == ["salalah-02", "salalah-04"]


def test_townhouse_maps_to_twin_villas(stock):
    cards = homes.pick(stock, {"community_slug": "hawana-salalah", "property_type": "Townhouse"})
    assert {card.home_id for card in cards} == {"salalah-10"}


def test_resort_and_type_without_a_match_falls_back_to_one_per_record(stock):
    cards = homes.pick(stock, {"community_slug": "jebel-sifah", "property_type": "Townhouse"})
    assert len(cards) == 5 and all(card.community == "jebel-sifah" for card in cards)


def test_one_home_and_zero_homes(stock):
    stock_one = copy.deepcopy(stock)
    for home in stock_one["homes"]:
        if home["id"] != "sifah-raya":
            home["available"] = False
    assert ids(homes.pick(stock_one, quiz(1367))) == ["sifah-raya"]
    for home in stock_one["homes"]:
        home["available"] = False
    assert homes.pick(stock_one, quiz(1367)) == []


def test_resort_is_never_swapped(stock):
    stock_sifah_gone = copy.deepcopy(stock)
    for home in stock_sifah_gone["homes"]:
        if home["community"] == "jebel-sifah":
            home["available"] = False
    assert homes.pick(stock_sifah_gone, quiz(1361)) == []


def test_max_cards_is_respected(stock):
    assert len(homes.pick(stock, {}, 4)) == 4
    assert len(homes.pick(stock, quiz(1361), 2)) == 2


def test_stock_problems(stock):
    today = date(2026, 12, 9)
    assert homes.stock_problem(stock, 14, today) == ""
    assert homes.stock_problem(stock, 1, today) == homes.PROBLEM_STALE
    assert homes.stock_problem(stock, 14, date(2026, 12, 5)) == homes.PROBLEM_FUTURE
    assert homes.stock_problem(stock, 14, date(2026, 12, 6)) == ""  # a day ahead is tolerated
    assert homes.stock_problem({}, 14, today) == homes.PROBLEM_NO_STOCK
    assert homes.stock_problem({**stock, "price_date": "bad"}, 14, today) == homes.PROBLEM_NO_STOCK


def test_sold_out_records_are_dropped(stock):
    every = {card.home_id for card in homes.pick(stock, {}, 10) + homes.pick(stock, quiz(1365))}
    assert not every & {"salalah-03", "salalah-s1", "salalah-05", "salalah-07", "salalah-s2", "salalah-s3"}


def test_other_coast(stock):
    assert homes.other_community(stock, quiz(1361), ["jebel-sifah"], []) == "hawana-salalah"
    assert homes.other_community(stock, quiz(1365), ["hawana-salalah"], []) == "jebel-sifah"
    # 1353: both resorts shown, the one with fewer cards shown wins.
    shown = ["sifah-heights", "sifah-solaris", "salalah-01"]
    assert homes.other_community(stock, quiz(1353), ["jebel-sifah", "hawana-salalah"], shown) == "hawana-salalah"
    other = homes.pick_other(stock, "hawana-salalah")
    assert len(other) == 7 and all(card.variant is None for card in other)


def test_find_card_restores_record_and_variant(stock):
    card = homes.find_card(stock, "salalah-10~3")
    assert card.home_id == "salalah-10" and card.variant == 3 and card.usd == 298124 and card.exact
    assert homes.find_card(stock, "salalah-10~99") is None
    assert homes.find_card(stock, "nope") is None
    assert homes.find_card(stock, "salalah-03").title == "Two-bedroom garden chalet"


# ------------------------------------------------------------------ card text


def carousel_cfg(**overrides):
    value = {
        "card_body_from": "{title} · {resort_short}\n{bua}{garden_or_plot} · {handover_short}\nFROM {usd} / {omr}",
        "card_body_exact": "{title} · {resort_short}\n{bua}{garden_or_plot} · {handover_short}\nEXACT {usd} / {omr}",
        "handover_ready": "READY",
        "handover_months": "KEYS {months}",
        "resort_names": {"hawana-salalah": "RESORT-S", "jebel-sifah": "RESORT-J"},
    }
    value.update(overrides)
    return value


def test_card_fields_without_overrides(stock):
    card = homes.find_card(stock, "salalah-10~1")
    text, problem = homes.card_body(card, carousel_cfg())
    assert problem == ""
    # 10.12: the stock wins - resort_short is the record's project.
    assert text == "One-bedroom twin villa · Lubana Island\n70 m² + 196 m² garden · KEYS 36\nEXACT 296,565 / 114,064"
    # A garden text without a digit is shown too ("Golf setting", "Golf or park plots").
    raya = homes.find_card(stock, "sifah-raya")
    assert homes.card_fields(raya, carousel_cfg())["garden_or_plot"] == " + Golf or park plots"
    assert homes.card_body(raya, carousel_cfg())[0].startswith("Single-storey villa on golf or park · Raya\n183 m²")
    # The site's en dashes become hyphens; without a project: resort_names.
    record = homes.find_card(stock, "salalah-10")
    assert homes.card_fields(record, carousel_cfg())["garden_or_plot"] == " + 183-197 m² garden"
    bare = copy.deepcopy(stock)
    for home in bare["homes"]:
        home.pop("project", None)
    assert homes.card_fields(homes.find_card(bare, "salalah-10"), carousel_cfg())["resort_short"] == "RESORT-S"
    # No area: the garden text without " + " in front (Golf Lake: "Golf setting · Ready now").
    golf = copy.deepcopy(stock)
    next(h for h in golf["homes"] if h["id"] == "sifah-golf-lake")["garden"] = "Golf setting"
    text, problem = homes.card_body(homes.find_card(golf, "sifah-golf-lake"), carousel_cfg())
    assert problem == "" and text.split("\n")[1] == "Golf setting · READY"


def test_variant_label_beats_the_record_override_garden(stock):
    cfg = carousel_cfg(
        card_overrides={
            "salalah-10": {"resort_short": "PHASE", "bua": "BUA", "garden_or_plot": " + RANGE"},
            "salalah-10~2": {"garden_or_plot": " + LOT"},
            "salalah-01": {"garden_or_plot": " + TERRACE"},
        }
    )
    # The lot's own garden, the other override fields still apply.
    assert "PHASE\nBUA + 190 m² garden ·" in homes.card_body(homes.find_card(stock, "salalah-10~0"), cfg)[0]
    # An override keyed by the lot itself beats its label.
    assert "PHASE\nBUA + LOT ·" in homes.card_body(homes.find_card(stock, "salalah-10~2"), cfg)[0]
    # The record card (no label) and a lot without a label: the override.
    assert "PHASE\nBUA + RANGE ·" in homes.card_body(homes.find_card(stock, "salalah-10"), cfg)[0]
    assert "67 m² + TERRACE ·" in homes.card_body(homes.find_card(stock, "salalah-01~1"), cfg)[0]


def test_too_long_card_is_refused_not_cut(stock):
    cfg = carousel_cfg(card_body_exact="{title} " + "x" * 200)
    text, problem = homes.card_body(homes.find_card(stock, "salalah-02"), cfg)
    assert "max 160" in problem


def test_too_many_line_breaks_are_refused(stock):
    cfg = carousel_cfg(card_body_exact="{title}\n{bua}\n{usd}\n{omr}")
    assert "line breaks" in homes.card_body(homes.find_card(stock, "salalah-02"), cfg)[1]


def test_missing_field_value_is_refused(stock):
    sold = homes.find_card(stock, "salalah-03")  # no price
    assert "placeholder" in homes.card_body(sold, carousel_cfg())[1]


# ------------------------------------------------------------------- the script


def test_script_validation_catches_shape_errors(script):
    broken = copy.deepcopy(script)
    del broken["nodes"]["bot"]
    broken["nodes"]["why"]["buttons"].append({"title": "Fourth", "go": "pay"})
    broken["nodes"]["pay"]["buttons"][0]["title"] = "A title well over twenty"
    broken["nodes"]["notready"]["buttons"][0]["go"] = "@nonsense"
    broken["nodes"]["coasts"]["buttons"][0]["go"] = "missing_node"
    broken["nodes"]["holding"]["text"] = "Hi {nobody}"
    broken["nodes"]["call"]["fallback"] = "nope"
    broken["carousel"]["card_body_from"] = "a\nb\nc\nd"
    errors = scenario.validate(broken)
    joined = "\n".join(errors)
    assert "nodes.bot: missing (required)" in joined
    assert "4 buttons, max 3" in joined
    assert "max 20" in joined
    assert "unknown action @nonsense" in joined
    assert "missing node 'missing_node'" in joined
    assert "{nobody}" in joined
    assert "nodes.call.fallback" in joined
    assert "carousel.card_body_from: more than 2 line breaks" in joined


def test_updates_action_is_refused_like_any_unknown_action(script):
    """Monthly updates were removed: @updates is an unknown action now, an
    updates_done node is just an extra node (no longer required)."""
    assert "updates_done" not in scenario.REQUIRED_NODES
    assert "@updates" not in scenario.ACTIONS
    assert scenario.validate(script) == []
    for node_id in ("notready", "nudge"):
        old = copy.deepcopy(script)
        old["nodes"][node_id]["buttons"].insert(0, {"title": "Some updates", "go": "@updates"})
        unknown = copy.deepcopy(script)
        unknown["nodes"][node_id]["buttons"].insert(0, {"title": "Some updates", "go": "@nonsense"})
        assert scenario.validate(old) == [f"nodes.{node_id}.buttons[0]: unknown action @updates"]
        assert scenario.validate(unknown) == [f"nodes.{node_id}.buttons[0]: unknown action @nonsense"]
    extra = copy.deepcopy(script)
    extra["nodes"]["updates_done"] = {"text": "TEST EXTRA", "buttons": []}
    assert scenario.validate(extra) == []


def test_comments_and_drafts_are_skipped(script):
    draft = copy.deepcopy(script)
    draft["_note"] = "a comment"
    draft["nodes"]["_comment"] = "text"
    draft["nodes"]["extra"] = {"_draft": True, "text": "x" * 5000, "buttons": "bad"}
    assert scenario.validate(draft) == []
    draft["nodes"]["why"]["buttons"][0]["go"] = "extra"  # a button may not lead to a draft
    assert any("missing node 'extra'" in error for error in scenario.validate(draft))


def test_render_refuses_an_unfilled_placeholder():
    assert scenario.render("A {day} B", {"day": "Thu"}) == "A Thu B"
    assert scenario.render("A{x}B", {"x": ""}) == "AB"
    with pytest.raises(scenario.Misconfigured):
        scenario.render("A {day}", {})


@pytest.mark.parametrize(
    "line, tidy",
    [
        (" · Ready now", "Ready now"),
        ("Ready now · ", "Ready now"),
        ("70 m² ·  · Keys", "70 m² · Keys"),
        ("a  b", "a b"),
        ("Title · Resort", "Title · Resort"),
    ],
)
def test_tidy_card_line(line, tidy):
    assert scenario.tidy_card_line(line) == tidy


@pytest.mark.django_db
def test_flow_clean_refuses_an_invalid_script(script, stock):
    flow = make_flow(warmup_enabled=True, warmup_script=script, warmup_homes=stock)
    flow.full_clean()
    flow.warmup_script = {"nodes": {}}
    with pytest.raises(ValidationError) as error:
        flow.full_clean()
    assert "warmup_script" in error.value.message_dict
    flow.warmup_script = script
    flow.warmup_homes = {"homes": []}
    with pytest.raises(ValidationError):
        flow.full_clean()


@pytest.mark.django_db
def test_flow_clean_accepts_a_flow_without_warmup():
    make_flow().full_clean()


def test_the_warmup_migration_only_adds():
    """0013_warmup: new fields with defaults and new tables; the one AlterField
    only adds a choice to WaqMessage.kind (no SQL change)."""
    from django.db.migrations.loader import MigrationLoader

    loader = MigrationLoader(None, ignore_no_migrations=True)
    waq = sorted(name for app, name in loader.disk_migrations if app == "waq")
    assert "0013_warmup" in waq
    migration = loader.disk_migrations[("waq", "0013_warmup")]
    kinds = {type(op).__name__ for op in migration.operations}
    assert kinds == {"AddField", "AlterField", "CreateModel"}
    altered = [op for op in migration.operations if type(op).__name__ == "AlterField"]
    assert [(op.model_name, op.name) for op in altered] == [("waqmessage", "kind")]


def test_the_bitrix_kinds_migration_only_adds_a_field_with_a_default():
    """0014 (v4, 11.12): the last one; one new field, filled by the database
    for rows written by the code running before the release (db_default)."""
    from django.db.migrations.loader import MigrationLoader

    loader = MigrationLoader(None, ignore_no_migrations=True)
    waq = sorted(name for app, name in loader.disk_migrations if app == "waq")
    assert waq[-1] == "0014_waqflow_notify_bitrix_kinds"
    migration = loader.disk_migrations[("waq", waq[-1])]
    assert migration.dependencies == [("waq", "0013_warmup")]
    assert [(type(op).__name__, op.model_name, op.name) for op in migration.operations] == [
        ("AddField", "waqflow", "notify_bitrix_kinds")
    ]
    field = migration.operations[0].field
    assert field.default == "" and field.db_default == "" and field.blank


@pytest.mark.django_db
def test_admin_form_refuses_an_invalid_script(script, stock):
    from django.contrib import admin as django_admin

    from separator.waq.models import WaqFlow

    model_admin = django_admin.site._registry[WaqFlow]
    form_class = model_admin.get_form(None)
    data = {
        "campaign_id": "90000000009",
        "name": "x",
        "enabled": "on",
        "warmup_enabled": "on",
        "warmup_script": json.dumps({"nodes": {}}),
        "warmup_homes": json.dumps(stock),
        "warmup_prices_max_age_days": 14,
        "warmup_call_flow_mode": "published",
        "warmup_nudge_after_min": 240,
        "warmup_nudge_before_min": 1380,
        "warmup_nudge_day_from_hour": 10,
        "warmup_nudge_day_to_hour": 20,
        "warmup_dialogue_days": 7,
    }
    form = form_class(data=data)
    assert not form.is_valid()
    assert "warmup_script" in form.errors
    data["warmup_script"] = json.dumps(script)
    form = form_class(data=data)
    assert form.is_valid(), form.errors


def test_house_name_stays_first_with_bedrooms_and_timing(stock):
    # The site's card of a 1-bedroom chalet, the quiz says 4 bedrooms: the
    # house first anyway, the others narrowed to 4 bedrooms (none fits here).
    payload = {"house_name": "One-bedroom lagoon chalet", "bedrooms": "4", "community_slug": "hawana-salalah"}
    cards, exact = homes.pick_with_match(stock, payload)
    assert ids(cards) == ["salalah-01"] and exact
    # 1 bedroom: the house, then the other types' cheapest that have 1 bedroom.
    cards, _exact = homes.pick_with_match(stock, {**payload, "bedrooms": "1"})
    assert ids(cards) == ["salalah-01", "salalah-10"]
    # A Sifah house with a timing: the house first, others keep the timing.
    cards, _exact = homes.pick_with_match(stock, {"house_name": "Single-storey villa on golf or park", "timing": "Ready now"})
    assert ids(cards) == ["sifah-raya", "sifah-heights"]
