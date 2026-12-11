"""The warmup script of a flow (WaqFlow.warmup_script): validation and rendering.

The fork is public: every text and button title a customer sees lives in the
script (the database), never here. This module only knows the SHAPE of the
script - which nodes must exist, Meta's limits, which placeholders exist - and
how to fill the placeholders.

Shape (see the spec, addendum A/B/E):

    {"bridge_delay_seconds": 7,
     "carousel": {"caption", "other_coast_caption", "single_caption",
                  "card_body_from", "card_body_exact", "handover_ready",
                  "handover_months", "resort_names", "card_overrides",
                  "button_pdf", "button_call", "max_cards"},
     "nodes": {"<id>": {"text", "buttons": [{"title", "go"}], "flow_cta", "fallback",
                        "day_buttons": {"from_hour", "to_hour", "buttons"},
                        "by_entry": {"<community_slug>": {"text", "buttons"}}}},
     "phrases": {"<name>": "text" | {"text", "by_entry": {"<community_slug>": "text"}}},
     "openline_notes": {"start", "booked", "human", "stopped", "operator", "fallback", "call_requested"},
     "form_fields": {"day": "<form key>", "time": "<form key>", "format": "<form key>"},
     "tz_label": "{city} ...",
     "flow_data": {"<form data key>": "text with {tz} {min_date} {max_date}" | list | number}}

Keys starting with "_" are comments; a node with "_draft": true is treated as
absent.

The entry of a lead is the page its quiz was on: lead.payload community_slug
(a resort's page), '' for the home page. A node's by_entry holds the text and
/ or the buttons for an entry (a missing key: the node's own); each variant is
validated as a node. phrases: the script's own placeholders for the node texts
(e.g. who calls), kept in the script, not in the code; a phrase given as
{"text", "by_entry"} differs by entry, and its texts may hold the plain
(text-only) phrases ({manager} = {manager_salalah} for Salalah's leads).

day_buttons: the node's buttons while the customer's local hour is in
from_hour <= h < to_hour (the call fallback: "Later today" by day,
"Tomorrow morning" at night); `buttons` the rest of the time. by_entry may
not change the buttons of such a node.

Validation runs when the flow is saved (WaqFlow.clean) AND right before
every send (the script may have been changed from a shell).
"""

import re

REQUIRED_NODES = (
    "bridge",
    "nudge",
    "plan",
    "call",
    "card_call",
    "booked",
    "booked_slot",
    "stop_done",
    "holding",
    "bot",
    "human_done",
)
# An empty text is allowed here: the flow's reply_stop is sent instead.
EMPTY_TEXT_ALLOWED = ("stop_done",)

ACTION_CALL = "@call"
ACTION_STOP = "@stop"
ACTION_OTHER_COAST = "@other_coast"
ACTION_HUMAN = "@human"
ACTION_SLOT = "@slot"
# "As soon as possible": a booking by the button's title, answered by booked_asap.
ACTION_ASAP = "@asap"
ACTIONS = (ACTION_CALL, ACTION_STOP, ACTION_OTHER_COAST, ACTION_HUMAN, ACTION_SLOT, ACTION_ASAP)

# Meta Cloud API limits.
BUTTON_TITLE_MAX = 20
BUTTONS_MAX = 3
BODY_MAX = 1024
CARD_BODY_MAX = 160
CARD_NEWLINES_MAX = 2
FLOW_CTA_MAX = 30
BUTTON_ID_MAX = 256
NODE_ID_MAX = 64  # WaqDialogue.last_node
CARDS_MIN = 2
CARDS_MAX = 10
BRIDGE_DELAY_MAX = 300

# Button ids (what Meta echoes back in button_reply.id).
GO_PREFIX = "waq:go:"
PDF_PREFIX = "waq:pdf:"
BOOK_PREFIX = "waq:book:"
FORM_PAYLOAD = "waq:form"

CARD_FIELDS = ("title", "resort_short", "bua", "garden_or_plot", "handover_short", "usd", "omr")
NODE_PLACEHOLDERS = frozenset(
    CARD_FIELDS
    + ("tz", "home_label", "other_resort", "day", "time", "format", "slot", "summary")
    + ("release_line", "release_detail")  # plan / plan_missing: from the stock record
    + ("price_from",)  # plan / plan_missing: carousel.price_from_word for a "from" price, else ""
)
CAROUSEL_TEXTS = (
    "caption",
    "other_coast_caption",
    "single_caption",
    "card_body_from",
    "card_body_exact",
    "handover_ready",
    "handover_months",
    "button_pdf",
    "button_call",
)
CAROUSEL_PLACEHOLDERS = {
    "caption": frozenset(),
    "closest_caption": frozenset(),
    "other_coast_caption": frozenset({"other_resort"}),
    "single_caption": frozenset(CARD_FIELDS + ("price_from",)),
    "single_closest_caption": frozenset(CARD_FIELDS + ("price_from",)),
    # One home type with several lots, as one "from" card: {n} lots, the
    # lots' {garden_range}, {usd} / {omr} of the cheapest lot.
    "single_type_caption": frozenset(CARD_FIELDS + ("price_from", "n", "garden_range")),
    "card_body_from": frozenset(CARD_FIELDS),
    "card_body_exact": frozenset(CARD_FIELDS),
    "handover_ready": frozenset(),
    "handover_months": frozenset({"months"}),
    "button_pdf": frozenset(),
    "button_call": frozenset(),
    "home_label": frozenset(CARD_FIELDS),
}
OVERRIDE_FIELDS = ("resort_short", "bua", "garden_or_plot")
# call_requested: at a call button's hand-over (once per dialogue, v4).
NOTE_KEYS = ("start", "booked", "human", "stopped", "operator", "fallback", "call_requested")
FORM_FIELD_KEYS = ("day", "time", "format")
TOP_LEVEL_KEYS = (
    "bridge_delay_seconds",
    "carousel",
    "nodes",
    "openline_notes",
    "form_fields",
    "tz_label",
    "flow_data",
    "phrases",
)
ENTRY_KEY = "by_entry"
DAY_BUTTONS = "day_buttons"
# Button-id tags of a node with day_buttons: its day set, its other set
# (a node without day_buttons keeps the plain "@slot:<index>").
DAY_TAG = "d"
NIGHT_TAG = "n"
ENTRY_FIELDS = ("text", "buttons")
ENTRY_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
PHRASE_MAX = 200
FLOW_DATA_PLACEHOLDERS = frozenset({"tz", "min_date", "max_date"})

DEFAULT_BRIDGE_DELAY = 7
DEFAULT_HOME_LABEL = "{title} · {resort_short}"

PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# Prices from the stock in a node text ({usd_salalah_10}, {omr_min_jebel_sifah},
# {keys_salalah_09}: homes.stock_values); whether the stock has them is
# checked against the stock (homes.stock_placeholder_problems) and at send.
STOCK_PLACEHOLDER_RE = re.compile(r"^(?:usd|omr|keys)_[a-z0-9_]+$")


class Misconfigured(Exception):
    """The script (or the stock) cannot produce this message: nothing is sent."""


def is_comment(key):
    return str(key).startswith("_")


def nodes(script):
    """The usable nodes: comments and drafts left out."""
    raw = (script or {}).get("nodes") if isinstance(script, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {
        key: value
        for key, value in raw.items()
        if not is_comment(key) and isinstance(value, dict) and not value.get("_draft")
    }


def entry(payload):
    """The lead's entry: the community_slug of its quiz ('' = the home page)."""
    value = payload.get("community_slug") if isinstance(payload, dict) else ""
    return value.strip() if isinstance(value, str) else ""


def resolve(node, entry_slug=""):
    """The node as the lead of this entry gets it: its by_entry variant's text
    and buttons over its own (by_entry itself left out)."""
    if not isinstance(node, dict):
        return node
    resolved = {key: value for key, value in node.items() if key != ENTRY_KEY}
    variants = node.get(ENTRY_KEY)
    variant = variants.get(entry_slug) if entry_slug and isinstance(variants, dict) else None
    if isinstance(variant, dict):
        resolved.update({key: variant[key] for key in ENTRY_FIELDS if key in variant})
    return resolved


def entry_nodes(script, entry_slug=""):
    """nodes() as the lead of this entry gets them (resolve)."""
    return {node_id: resolve(node, entry_slug) for node_id, node in nodes(script).items()}


def _raw_phrases(script):
    value = (script or {}).get("phrases") if isinstance(script, dict) else None
    if not isinstance(value, dict):
        return {}
    return {key: text for key, text in value.items() if not is_comment(key)}


def phrase_names(script):
    """Every phrase name (a placeholder a node text may use)."""
    return {key for key, text in _raw_phrases(script).items() if isinstance(text, (str, dict))}


def phrases(script, entry_slug=""):
    """The script's own placeholders ({manager_salalah} ...): name -> text, as
    the lead of this entry gets them: a {"text", "by_entry"} phrase takes its
    entry's text (else its own) filled with the plain phrases. Raises
    Misconfigured on a placeholder that is not a plain phrase."""
    raw = _raw_phrases(script)
    plain = {key: text for key, text in raw.items() if isinstance(text, str)}
    result = dict(plain)
    for key, value in raw.items():
        if not isinstance(value, dict):
            continue
        variants = value.get(ENTRY_KEY) if isinstance(value.get(ENTRY_KEY), dict) else {}
        text = variants.get(entry_slug) if entry_slug else None
        if not isinstance(text, str):
            text = value.get("text")
        if isinstance(text, str):
            result[key] = render(text, plain)
    return result


def type_caption(script):
    """The script has single_type_caption: one home type with several lots
    goes as one "from" card (homes.pick_with_match type_cards)."""
    value = carousel(script).get("single_type_caption")
    return isinstance(value, str) and bool(value.strip())


def carousel(script):
    value = (script or {}).get("carousel") if isinstance(script, dict) else None
    return value if isinstance(value, dict) else {}


def notes(script):
    value = (script or {}).get("openline_notes") if isinstance(script, dict) else None
    return value if isinstance(value, dict) else {}


def note(script, key):
    value = notes(script).get(key)
    return value.strip() if isinstance(value, str) else ""


def bridge_delay(script):
    value = (script or {}).get("bridge_delay_seconds", DEFAULT_BRIDGE_DELAY)
    return value if isinstance(value, int) and not isinstance(value, bool) else DEFAULT_BRIDGE_DELAY


def max_cards(script):
    value = carousel(script).get("max_cards", CARDS_MAX)
    if not isinstance(value, int) or isinstance(value, bool):
        return CARDS_MAX
    return max(CARDS_MIN, min(CARDS_MAX, value))


def placeholders(text):
    return set(PLACEHOLDER_RE.findall(text or ""))


# The nodes a call request goes through (@call, "Book a call" on a card).
CALL_NODES = ("call", "card_call")
# Optional answers to a booking by a slot, used instead of booked_slot when
# the script has them (warmup.booked_slot_node): a long or cut {slot} (the
# customer's words are not repeated), a {slot} naming its own time zone.
BOOKED_SLOT_LONG = "booked_slot_long"
BOOKED_SLOT_OWN_TZ = "booked_slot_own_tz"


def slot_ask_nodes(script):
    """The nodes that ask the customer to type a day and time: each call node
    without a form, or the fallback of a call node with a form (the text sent
    while the form is not available). A form message itself is not one."""
    all_nodes = nodes(script)
    found = set()
    for node_id in CALL_NODES:
        node = all_nodes.get(node_id)
        if node is None:
            continue
        if node.get("flow_cta"):
            fallback = node.get("fallback")
            if isinstance(fallback, str) and fallback in all_nodes:
                found.add(fallback)
        else:
            found.add(node_id)
    return found


def topics(script, entry_slug=""):
    """The topics of the dialogue: the bridge's buttons (for this entry) going
    to a node, in their order, as (node, title)."""
    all_nodes = nodes(script)
    bridge = resolve(all_nodes.get("bridge") or {}, entry_slug)
    return [
        (button["go"], button["title"])
        for button in bridge.get("buttons") or []
        if isinstance(button, dict) and isinstance(button.get("go"), str) and button["go"] in all_nodes
    ]


# The answer to the "As soon as possible" button (@asap); required once a
# button goes to @asap.
BOOKED_ASAP = "booked_asap"

# Nodes the code itself sends by id (not only through a button).
SENT_BY_CODE = REQUIRED_NODES + ("plan_missing", "notready", BOOKED_SLOT_LONG, BOOKED_SLOT_OWN_TZ, BOOKED_ASAP)


def reachable_nodes(script, entry_slug=""):
    """The nodes a lead of this entry can get: those the code sends by id, the
    fallbacks of the form nodes, then every node a button of a reachable node
    (as resolved for the entry) leads to. E.g. a node only the home page's
    bridge leads to is not reachable for a resort's entry."""
    all_nodes = entry_nodes(script, entry_slug)
    todo = [node_id for node_id in SENT_BY_CODE if node_id in all_nodes]
    found = set()
    while todo:
        node_id = todo.pop()
        if node_id in found:
            continue
        found.add(node_id)
        node = all_nodes[node_id]
        targets = [node.get("fallback")] + [b.get("go") for b in all_buttons(node) if isinstance(b, dict)]
        todo.extend(t for t in targets if isinstance(t, str) and t in all_nodes and t not in found)
    return found


def all_buttons(node):
    """Both button sets of a node: `buttons`, then day_buttons' (if any)."""
    if not isinstance(node, dict):
        return []
    buttons = node.get("buttons") if isinstance(node.get("buttons"), list) else []
    day = node.get(DAY_BUTTONS)
    day_buttons = day.get("buttons") if isinstance(day, dict) and isinstance(day.get("buttons"), list) else []
    return list(buttons) + list(day_buttons)


def go_button_id(go, index, tag=""):
    """The reply-button id of a node button. @slot buttons carry their index
    (with the set's tag in a node with day_buttons: "@slot:d1", "@slot:n1"):
    the title is restored from what was sent, never read from the id."""
    if go == ACTION_SLOT:
        return f"{GO_PREFIX}{ACTION_SLOT}:{tag}{index}"
    return f"{GO_PREFIX}{go}"


def slot_index(button_id):
    """(tag, index) of an @slot button id ("waq:go:@slot:d1" -> ("d", 1);
    the plain "@slot:1" -> ("", 1)); (None, None) if it is not one."""
    match = re.fullmatch(re.escape(GO_PREFIX + ACTION_SLOT) + r":([a-z]?)(\d+)", button_id or "")
    if not match:
        return None, None
    return match.group(1), int(match.group(2))


# ------------------------------------------------------------------ validation


def _check_text(errors, where, value, limit, allowed, required=True, stock=False):
    if not isinstance(value, str):
        errors.append(f"{where}: must be a text")
        return
    if required and not value.strip():
        errors.append(f"{where}: empty")
    if len(value) > limit:
        errors.append(f"{where}: {len(value)} chars, max {limit}")
    unknown = placeholders(value) - set(allowed)
    if stock:
        unknown = {name for name in unknown if not STOCK_PLACEHOLDER_RE.match(name)}
    if unknown:
        errors.append(f"{where}: unknown placeholder(s) {', '.join('{' + name + '}' for name in sorted(unknown))}")


def _check_title(errors, where, value):
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where}: button title empty")
    elif len(value) > BUTTON_TITLE_MAX:
        errors.append(f"{where}: button title {value!r} is {len(value)} chars, max {BUTTON_TITLE_MAX}")


def _validate_carousel(errors, value):
    if not isinstance(value, dict):
        errors.append("carousel: missing or not an object")
        return
    for key in CAROUSEL_TEXTS:
        if key not in value:
            errors.append(f"carousel.{key}: missing")
            continue
        if key in ("button_pdf", "button_call"):
            _check_title(errors, f"carousel.{key}", value[key])
            continue
        limit = CARD_BODY_MAX * 2 if key.startswith("card_body") else BODY_MAX
        _check_text(errors, f"carousel.{key}", value[key], limit, CAROUSEL_PLACEHOLDERS[key])
        if key.startswith("card_body") and isinstance(value[key], str):
            if value[key].count("\n") > CARD_NEWLINES_MAX:
                errors.append(f"carousel.{key}: more than {CARD_NEWLINES_MAX} line breaks")
    if "closest_caption" in value:
        _check_text(errors, "carousel.closest_caption", value["closest_caption"], BODY_MAX, frozenset())
    if "single_closest_caption" in value:
        _check_text(
            errors, "carousel.single_closest_caption", value["single_closest_caption"], BODY_MAX,
            CAROUSEL_PLACEHOLDERS["single_closest_caption"],
        )
    if "single_type_caption" in value:
        _check_text(
            errors, "carousel.single_type_caption", value["single_type_caption"], BODY_MAX,
            CAROUSEL_PLACEHOLDERS["single_type_caption"],
        )
    if "home_label" in value:
        _check_text(errors, "carousel.home_label", value["home_label"], 200, CAROUSEL_PLACEHOLDERS["home_label"])
    if "price_from_word" in value:
        # The word put before a "from" price in the plan nodes ({price_from}); may end with a space.
        if not isinstance(value["price_from_word"], str) or len(value["price_from_word"]) > 20 or placeholders(value["price_from_word"]):
            errors.append("carousel.price_from_word: a short text without placeholders")
    by_resort = value.get("button_pdf_by_resort", {})
    if not isinstance(by_resort, dict):
        errors.append("carousel.button_pdf_by_resort: must map a community to a button title")
    else:
        for community, title in by_resort.items():
            if not is_comment(community):
                _check_title(errors, f"carousel.button_pdf_by_resort.{community}", title)
    if "max_cards" in value:
        cards = value["max_cards"]
        if not isinstance(cards, int) or isinstance(cards, bool) or not CARDS_MIN <= cards <= CARDS_MAX:
            errors.append(f"carousel.max_cards: must be {CARDS_MIN}..{CARDS_MAX}")
    names = value.get("resort_names", {})
    if not isinstance(names, dict) or not all(isinstance(v, str) and v.strip() for v in names.values()):
        errors.append("carousel.resort_names: must map a community to a non-empty name")
    overrides = value.get("card_overrides", {})
    if not isinstance(overrides, dict):
        errors.append("carousel.card_overrides: must be an object")
    else:
        for home_id, fields in overrides.items():
            if is_comment(home_id):
                continue
            if not isinstance(fields, dict):
                errors.append(f"carousel.card_overrides.{home_id}: must be an object")
                continue
            for field, text in fields.items():
                if is_comment(field):
                    continue
                if field not in OVERRIDE_FIELDS:
                    errors.append(f"carousel.card_overrides.{home_id}.{field}: unknown field")
                elif not isinstance(text, str):
                    errors.append(f"carousel.card_overrides.{home_id}.{field}: must be a text")


def _validate_buttons(errors, where, buttons, all_nodes):
    if buttons is None:
        buttons = []
    if not isinstance(buttons, list):
        errors.append(f"{where}: must be a list")
        return []
    if len(buttons) > BUTTONS_MAX:
        errors.append(f"{where}: {len(buttons)} buttons, max {BUTTONS_MAX}")
    for index, button in enumerate(buttons):
        bwhere = f"{where}[{index}]"
        if not isinstance(button, dict):
            errors.append(f"{bwhere}: must be an object")
            continue
        _check_title(errors, bwhere, button.get("title"))
        go = button.get("go")
        if not isinstance(go, str) or not go:
            errors.append(f"{bwhere}: no go")
        elif go.startswith("@"):
            if go not in ACTIONS:
                errors.append(f"{bwhere}: unknown action {go}")
            elif go == ACTION_ASAP and BOOKED_ASAP not in all_nodes:
                errors.append(f"{bwhere}: {ACTION_ASAP} needs the node {BOOKED_ASAP}")
        elif go not in all_nodes:
            errors.append(f"{bwhere}: go to a missing node {go!r}")
        elif len(go_button_id(go, index)) > BUTTON_ID_MAX:
            errors.append(f"{bwhere}: button id too long")
    titles = [b.get("title") for b in buttons if isinstance(b, dict)]
    if len(set(titles)) != len(titles):
        errors.append(f"{where}: duplicate titles")
    return buttons


def _validate_day_buttons(errors, where, node, all_nodes):
    """day_buttons: {"from_hour", "to_hour", "buttons"}, 0 <= from < to <= 24
    (the customer's local hour), buttons as a node's; not on a form node."""
    day = node[DAY_BUTTONS]
    where = f"{where}.{DAY_BUTTONS}"
    if not isinstance(day, dict):
        errors.append(f"{where}: must be {{from_hour, to_hour, buttons}}")
        return
    unknown = [key for key in day if not is_comment(key) and key not in ("from_hour", "to_hour", "buttons")]
    if unknown:
        errors.append(f"{where}: unknown key(s) {', '.join(unknown)}")
    hours = [day.get("from_hour"), day.get("to_hour")]
    if not all(isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 24 for h in hours) or hours[0] >= hours[1]:
        errors.append(f"{where}: from_hour and to_hour must be whole hours, 0 <= from_hour < to_hour <= 24")
    if not isinstance(day.get("buttons"), list) or not day["buttons"]:
        errors.append(f"{where}.buttons: must be a non-empty list")
    else:
        _validate_buttons(errors, f"{where}.buttons", day["buttons"], all_nodes)
    if "flow_cta" in node:
        errors.append(f"{where}: a form node has no reply buttons")


def _validate_node(errors, node_id, node, all_nodes, allowed=NODE_PLACEHOLDERS, where=None):
    where = where or f"nodes.{node_id}"
    text = node.get("text", "")
    _check_text(errors, f"{where}.text", text, BODY_MAX, allowed, required=node_id not in EMPTY_TEXT_ALLOWED, stock=True)
    buttons = _validate_buttons(errors, f"{where}.buttons", node.get("buttons", []), all_nodes)
    if DAY_BUTTONS in node:
        _validate_day_buttons(errors, where, node, all_nodes)
    if "flow_cta" in node:
        cta = node.get("flow_cta")
        if not isinstance(cta, str) or not cta.strip() or len(cta) > FLOW_CTA_MAX:
            errors.append(f"{where}.flow_cta: 1..{FLOW_CTA_MAX} chars")
        if buttons:
            errors.append(f"{where}: a form node has no reply buttons")
        fallback = node.get("fallback")
        if not isinstance(fallback, str) or fallback not in all_nodes:
            errors.append(f"{where}.fallback: must name an existing node")
        elif "flow_cta" in all_nodes[fallback]:
            errors.append(f"{where}.fallback: the fallback node must not be a form")
    elif "fallback" in node:
        errors.append(f"{where}.fallback: only for a node with flow_cta")


def _validate_entries(errors, node_id, node, all_nodes, allowed):
    """by_entry: each variant, put over the node, passes the node's checks."""
    if ENTRY_KEY not in node:
        return
    variants = node[ENTRY_KEY]
    where = f"nodes.{node_id}.{ENTRY_KEY}"
    if not isinstance(variants, dict):
        errors.append(f"{where}: must map a community_slug to {{text, buttons}}")
        return
    for slug, variant in variants.items():
        if is_comment(slug):
            continue
        if not isinstance(slug, str) or not ENTRY_RE.match(slug):
            errors.append(f"{where}.{slug}: not a community_slug")
            continue
        if not isinstance(variant, dict):
            errors.append(f"{where}.{slug}: must be an object")
            continue
        unknown = [key for key in variant if not is_comment(key) and key not in ENTRY_FIELDS]
        if unknown:
            errors.append(f"{where}.{slug}: only {', '.join(ENTRY_FIELDS)} may differ, not {', '.join(unknown)}")
        if DAY_BUTTONS in node and "buttons" in variant:
            errors.append(f"{where}.{slug}: the buttons of a node with {DAY_BUTTONS} may not differ by entry")
        _validate_node(errors, node_id, resolve(node, slug), all_nodes, allowed, where=f"{where}.{slug}")


def _check_phrase(errors, where, text, plain):
    """A phrase's text: non-empty, short; a plain phrase has no placeholders,
    a variant's text only plain phrases (`plain`)."""
    if not isinstance(text, str) or not text.strip():
        errors.append(f"{where}: must be a non-empty text")
    elif len(text) > PHRASE_MAX:
        errors.append(f"{where}: at most {PHRASE_MAX} chars")
    elif placeholders(text) - plain:
        names = ", ".join("{" + name + "}" for name in sorted(placeholders(text) - plain))
        what = "only plain phrases as placeholders" if plain else "no placeholders"
        errors.append(f"{where}: {what}, not {names}")


def _validate_phrases(errors, value):
    if not isinstance(value, dict):
        errors.append("phrases: must map a placeholder name to a text or {text, by_entry}")
        return
    plain = {name for name, text in value.items() if not is_comment(name) and isinstance(text, str)}
    for name, text in value.items():
        if is_comment(name):
            continue
        if not PLACEHOLDER_RE.fullmatch("{" + str(name) + "}") or STOCK_PLACEHOLDER_RE.match(name):
            errors.append(f"phrases.{name}: not a usable placeholder name")
        elif name in NODE_PLACEHOLDERS:
            errors.append(f"phrases.{name}: taken by a built-in placeholder")
        if not isinstance(text, dict):
            _check_phrase(errors, f"phrases.{name}", text, frozenset())
            continue
        unknown = [key for key in text if not is_comment(key) and key not in ("text", ENTRY_KEY)]
        if unknown:
            errors.append(f"phrases.{name}: only text and {ENTRY_KEY}, not {', '.join(unknown)}")
        _check_phrase(errors, f"phrases.{name}.text", text.get("text"), plain)
        variants = text.get(ENTRY_KEY, {})
        if not isinstance(variants, dict):
            errors.append(f"phrases.{name}.{ENTRY_KEY}: must map a community_slug to a text")
            continue
        for slug, variant in variants.items():
            if is_comment(slug):
                continue
            if not isinstance(slug, str) or not ENTRY_RE.match(slug):
                errors.append(f"phrases.{name}.{ENTRY_KEY}.{slug}: not a community_slug")
                continue
            _check_phrase(errors, f"phrases.{name}.{ENTRY_KEY}.{slug}", variant, plain)


def validate(script):
    """All problems of the script as a list of short English lines ([] = valid)."""
    errors = []
    if not isinstance(script, dict):
        return ["script: must be a JSON object"]
    for key in script:
        if not is_comment(key) and key not in TOP_LEVEL_KEYS:
            errors.append(f"{key}: unknown key")
    delay = script.get("bridge_delay_seconds", DEFAULT_BRIDGE_DELAY)
    if not isinstance(delay, int) or isinstance(delay, bool) or not 0 <= delay <= BRIDGE_DELAY_MAX:
        errors.append(f"bridge_delay_seconds: must be 0..{BRIDGE_DELAY_MAX}")
    _validate_carousel(errors, script.get("carousel"))
    if not isinstance(script.get("nodes"), dict):
        errors.append("nodes: missing or not an object")
    all_nodes = nodes(script)
    allowed = NODE_PLACEHOLDERS
    if "phrases" in script:
        _validate_phrases(errors, script["phrases"])
        allowed = NODE_PLACEHOLDERS | phrase_names(script)
    for node_id in REQUIRED_NODES:
        if node_id not in all_nodes:
            errors.append(f"nodes.{node_id}: missing (required)")
    for node_id, node in all_nodes.items():
        if len(node_id) > NODE_ID_MAX:
            errors.append(f"nodes.{node_id[:20]}...: node id longer than {NODE_ID_MAX} chars")
        _validate_node(errors, node_id, resolve(node), all_nodes, allowed)
        _validate_entries(errors, node_id, node, all_nodes, allowed)
    raw_notes = script.get("openline_notes", {})
    if not isinstance(raw_notes, dict):
        errors.append("openline_notes: must be an object")
    else:
        for key, value in raw_notes.items():
            if is_comment(key):
                continue
            if key not in NOTE_KEYS:
                errors.append(f"openline_notes.{key}: unknown key")
            elif not isinstance(value, str):
                errors.append(f"openline_notes.{key}: must be a text")
    form_fields = script.get("form_fields", {})
    if not isinstance(form_fields, dict) or not all(
        key in FORM_FIELD_KEYS and isinstance(value, str) and value for key, value in form_fields.items()
        if not is_comment(key)
    ):
        errors.append(f"form_fields: must map {', '.join(FORM_FIELD_KEYS)} to form keys")
    if "tz_label" in script:
        label = script["tz_label"]
        if not isinstance(label, str) or placeholders(label) - {"city"}:
            errors.append("tz_label: a text with {city} as its only placeholder")
    flow_data = script.get("flow_data", {})
    if not isinstance(flow_data, dict):
        errors.append("flow_data: must be an object")
    else:
        for key, value in flow_data.items():
            if isinstance(value, str) and placeholders(value) - FLOW_DATA_PLACEHOLDERS:
                errors.append(f"flow_data.{key}: only {{tz}}, {{min_date}}, {{max_date}} may be filled")
    return errors


# ------------------------------------------------------------------- rendering


def render(text, values):
    """Fill {placeholders} from `values`. A placeholder without a value (absent
    or None) raises Misconfigured: a customer never sees "{day}". An empty
    string is a value (e.g. no garden)."""

    def fill(match):
        name = match.group(1)
        value = values.get(name)
        if value is None:
            raise Misconfigured(f"placeholder {{{name}}} has no value")
        return str(value)

    return PLACEHOLDER_RE.sub(fill, text or "")


_EDGE_SEPARATORS = re.compile(r"^(?:\s*·\s*)+|(?:\s*·\s*)+$")
_EMPTY_SEGMENT = re.compile(r"·\s*·")


def tidy_card_line(line):
    """One line of a card text after the fields were filled: an empty field must
    not leave a dangling " · " at either end, an empty " ·  · " segment or a
    double space (e.g. an apartment with no area and no garden: "Ready now")."""
    previous = None
    while previous != line:
        previous = line
        line = _EMPTY_SEGMENT.sub("·", line)
    line = re.sub(r" {2,}", " ", line)
    line = _EDGE_SEPARATORS.sub("", line)
    return line.strip()


def tidy_card_text(text):
    return "\n".join(tidy_card_line(line) if line.strip() else "" for line in text.split("\n"))


def tidy_node_text(text):
    """A node filled with card fields (plan / plan_missing): card-line tidying
    per line, a line left empty by empty fields dropped, at most one blank
    line in a row."""
    lines = [tidy_card_line(line) if line.strip() else "" for line in text.split("\n")]
    kept = []
    for line in lines:
        if not line and (not kept or not kept[-1]):
            continue
        kept.append(line)
    return "\n".join(kept).strip()
