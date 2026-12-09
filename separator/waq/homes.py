"""The homes of a warmup carousel: stock validation, picking and card texts.

Pure functions: no database, no HTTP. The stock (WaqFlow.warmup_homes) is the
site's export (one record = one home type card of the site, optionally with
per-lot `variants`); prices are the site's, VAT included, and are only
formatted here, never recalculated.

Picking (spec section 4) works on the lead's quiz answers in lead.payload:
community_slug, property_type, house_name, request.
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import scenario

COMMUNITIES = ("hawana-salalah", "jebel-sifah")

# Quiz text (lower case, substring) -> stock types. Data matching, not texts.
# A townhouse is not in the stock: the closest are the attached twin villas.
TYPE_KEYWORDS = (
    ("apartment", ("apartment",)),
    ("chalet", ("chalet",)),
    ("townhouse", ("twin villa",)),
    ("villa", ("villa", "twin villa", "detached home")),
)
UNSET_TYPES = ("unknown", "not sure")

PROBLEM_NO_STOCK = "нет стока"
PROBLEM_STALE = "прайс старый"
PROBLEM_FUTURE = "дата прайса в будущем"
PROBLEM_NO_HOMES = "0 домов"


@dataclass(frozen=True)
class Card:
    """One carousel card: a stock record, or one of its variants."""

    card_id: str  # "<id>" or "<id>~<n>"
    home: dict = field(compare=False, hash=False)
    variant: int | None = None
    usd: int = 0
    omr: int = 0
    exact: bool = True
    label: str = ""

    @property
    def home_id(self):
        return self.home["id"]

    @property
    def community(self):
        return self.home["community"]

    @property
    def title(self):
        return self.home["title"]


# ---------------------------------------------------------------------- stock


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def valid_record(home):
    """A record a card can be made of: available, priced, with an image."""
    if not isinstance(home, dict):
        return False
    if home.get("available") is not True:
        return False
    for key in ("id", "community", "title", "type", "card_image"):
        if not isinstance(home.get(key), str) or not home[key].strip():
            return False
    if "~" in home["id"] or ":" in home["id"]:
        return False  # would break the card id format
    return _number(home.get("usd")) and _number(home.get("omr"))


def records(stock):
    """All records of the stock that are dicts (available or not)."""
    homes = (stock or {}).get("homes") if isinstance(stock, dict) else None
    return [home for home in homes or [] if isinstance(home, dict)]


def usable(stock):
    return [home for home in records(stock) if valid_record(home)]


def price_date(stock):
    try:
        return date.fromisoformat(str((stock or {}).get("price_date")))
    except (TypeError, ValueError):
        return None


def stock_problem(stock, max_age_days, today):
    """'' if the stock may be shown today, else the reason (Russian, for the
    deal comment and the notification)."""
    if not usable(stock):
        return PROBLEM_NO_STOCK
    when = price_date(stock)
    if when is None:
        return PROBLEM_NO_STOCK
    if when > today + timedelta(days=1):
        return PROBLEM_FUTURE
    if (today - when).days > max_age_days:
        return PROBLEM_STALE
    return ""


def validate_stock(stock):
    """Problems of the stock's shape (for the admin and the dry run)."""
    errors = []
    if not isinstance(stock, dict):
        return ["homes: must be a JSON object"]
    if price_date(stock) is None:
        errors.append("homes.price_date: missing or not YYYY-MM-DD")
    if not isinstance(stock.get("homes"), list):
        errors.append("homes.homes: must be a list")
        return errors
    seen = set()
    for index, home in enumerate(stock["homes"]):
        if not isinstance(home, dict):
            errors.append(f"homes[{index}]: not an object")
            continue
        home_id = home.get("id")
        if home_id in seen:
            errors.append(f"homes[{index}]: duplicate id {home_id}")
        seen.add(home_id)
    if not usable(stock):
        errors.append("homes: no available record with a price and an image")
    return errors


# ---------------------------------------------------------------------- cards


def record_card(home):
    return Card(
        card_id=home["id"],
        home=home,
        usd=int(home["usd"]),
        omr=int(home["omr"]),
        exact=not home.get("price_from"),
    )


def variant_cards(home):
    """One card per variant (exact price); a record without variants: itself."""
    variants = home.get("variants")
    if not isinstance(variants, list) or not variants:
        return [record_card(home)]
    cards = []
    for index, variant in enumerate(variants):
        if not isinstance(variant, dict) or not (_number(variant.get("usd")) and _number(variant.get("omr"))):
            continue
        cards.append(
            Card(
                card_id=f"{home['id']}~{index}",
                home=home,
                variant=index,
                usd=int(variant["usd"]),
                omr=int(variant["omr"]),
                exact=True,
                label=(variant.get("label") or "").strip() if isinstance(variant.get("label"), str) else "",
            )
        )
    return cards or [record_card(home)]


def find_card(stock, card_id):
    """The card behind a button id (`<id>` or `<id>~<n>`), among ALL records
    (a home sold out since the carousel still gets its plan). None if unknown."""
    home_id, _, variant = str(card_id or "").partition("~")
    home = next((h for h in records(stock) if h.get("id") == home_id), None)
    if home is None or not isinstance(home.get("title"), str):
        return None
    if not variant:
        usd, omr = home.get("usd"), home.get("omr")
        return Card(
            card_id=home_id,
            home=home,
            usd=int(usd) if _number(usd) else 0,
            omr=int(omr) if _number(omr) else 0,
            exact=not home.get("price_from"),
        )
    try:
        index = int(variant)
        item = home["variants"][index]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if not isinstance(item, dict):
        return None
    return Card(
        card_id=f"{home_id}~{index}",
        home=home,
        variant=index,
        usd=int(item["usd"]) if _number(item.get("usd")) else 0,
        omr=int(item["omr"]) if _number(item.get("omr")) else 0,
        exact=True,
        label=item.get("label").strip() if isinstance(item.get("label"), str) else "",
    )


# -------------------------------------------------------------------- picking


def wanted_types(property_type):
    """Stock types for the quiz answer, or None if the type is not set."""
    text = str(property_type or "").strip().lower()
    if not text or text in UNSET_TYPES:
        return None
    types = set()
    for keyword, mapped in TYPE_KEYWORDS:
        if keyword in text:
            types.update(mapped)
    return types or None


def _cheapest_first(cards):
    return sorted(cards, key=lambda card: (card.usd, card.card_id))


def _per_record(homes):
    return _cheapest_first([record_card(home) for home in homes])


def _balanced(by_community, limit):
    """Round robin over the communities (each one's cheapest first), then the
    selection cheapest first: as even between the resorts as the stock allows."""
    queues = {community: list(cards) for community, cards in by_community.items() if cards}
    picked = []
    while queues and len(picked) < limit:
        for community in sorted(queues):
            if len(picked) >= limit:
                break
            picked.append(queues[community].pop(0))
        queues = {community: cards for community, cards in queues.items() if cards}
    return _cheapest_first(picked)


def _one_per_type(homes):
    """The cheapest record of each stock type."""
    best = {}
    for card in _per_record(homes):
        best.setdefault(card.home["type"], card)
    return _cheapest_first(best.values())


# Optional quiz answers (the site may send them): "not set" values.
ANY_ANSWERS = ("", "any", "__any__", "doesn't matter", "does not matter", "flexible")
# Sifah's timing answers -> keys_months range (data matching, not texts).
TIMING_MONTHS = (("ready", (0, 0)), ("two year", (13, 30)), ("three year", (31, 48)))


def _said(payload, key):
    value = str(payload.get(key) or "").strip().lower().replace("\u2019", "'")
    return "" if value in ANY_ANSWERS else value


def wanted_bedrooms(payload):
    """Bedrooms asked for (Studio = 0), or None if not set."""
    text = _said(payload, "bedrooms")
    if not text:
        return None
    if "studio" in text:
        return 0
    digits = re.search(r"\d+", text)
    return int(digits.group(0)) if digits else None


def wanted_months(payload):
    """(min, max) keys_months for the timing answer, or None if not set."""
    text = _said(payload, "timing")
    for keyword, months in TIMING_MONTHS:
        if keyword in text:
            return months
    return None


def _bedroom_range(home):
    beds = home.get("bedrooms")
    if isinstance(beds, list) and len(beds) == 2 and all(isinstance(b, int) and not isinstance(b, bool) for b in beds):
        return beds
    return None


def _misses(home, types, beds, months):
    """Sort key of a record against the wishes: (number of misses, distance in
    bedrooms, price). A record without the data misses that wish."""
    miss_type = bool(types) and home["type"] not in types
    span = _bedroom_range(home)
    miss_beds = beds is not None and not (span and span[0] <= beds <= span[1])
    far_beds = 0 if not miss_beds else (min(abs(beds - edge) for edge in span) if span else 99)
    keys = home.get("keys_months")
    has_keys = isinstance(keys, int) and not isinstance(keys, bool)
    miss_keys = months is not None and not (has_keys and months[0] <= keys <= months[1])
    return (miss_type + miss_beds + miss_keys, far_beds, home["usd"])


def pick_with_match(stock, payload, limit=scenario.CARDS_MAX):
    """(cards, exact). Without bedrooms / timing in the quiz: pick() as it
    always was, exact. With them: the exact matches (type, bedrooms within the
    record's range, keys in the timing range) go through rules 3-5; with no
    exact match, the closest homes of the same resort (never another resort):
    fewest misses, then nearest in bedrooms, then price; half of the places to
    the type asked for, half to what keeps the other wishes; exact=False (the
    carousel then takes closest_caption)."""
    payload = payload if isinstance(payload, dict) else {}
    beds = wanted_bedrooms(payload)
    months = wanted_months(payload)
    if beds is None and months is None:
        return _pick(stock, payload, limit), True
    house_name = str(payload.get("house_name") or "").strip().lower()
    if house_name and any(str(h.get("title") or "").strip().lower() == house_name for h in records(stock)):
        # Rule 3 on the whole stock: the house of the site's card stays first;
        # only the other cards are narrowed to the bedrooms / timing.
        cards = _pick(stock, payload, limit)
        house = cards[:1] if cards and cards[0].title.strip().lower() == house_name else []
        rest = cards[len(house):]
        fitting = [card for card in rest if _misses(card.home, None, beds, months)[0] == 0]
        if fitting or house:
            return house + fitting, True
        return rest, False
    types = wanted_types(payload.get("property_type"))
    community = str(payload.get("community_slug") or "").strip()
    candidates = [h for h in usable(stock) if not community or h["community"] == community]
    exact = [h for h in candidates if _misses(h, types, beds, months)[0] == 0]
    if exact:
        exact_ids = {h["id"] for h in exact}
        narrowed = dict(stock, homes=[h for h in records(stock) if h.get("id") in exact_ids])
        return _pick(narrowed, payload, limit), True
    ranked = sorted(candidates, key=lambda h: _misses(h, types, beds, months))
    if not ranked:
        return [], False
    least = _misses(ranked[0], types, beds, months)[0]
    near = [h for h in ranked if _misses(h, types, beds, months)[0] == least]
    if types and limit >= 2:
        same = [h for h in near if h["type"] in types]
        other = [h for h in near if h["type"] not in types]
        take = same[: limit - min(len(other), limit // 2)]
        near = take + other[: limit - len(take)]
    return [record_card(home) for home in near[:limit]], False


def pick(stock, payload, limit=scenario.CARDS_MAX):
    """The cards for the lead's quiz answers (rules 3-8 of the spec, plus the
    optional bedrooms / timing answers: see pick_with_match)."""
    return pick_with_match(stock, payload, limit)[0]


def _pick(stock, payload, limit):
    """Rules 3-8 on the stock given."""
    homes = usable(stock)
    community = str(payload.get("community_slug") or "").strip()
    types = wanted_types(payload.get("property_type"))
    house_name = str(payload.get("house_name") or "").strip().lower()
    waitlist = str(payload.get("request") or "").strip().lower() == "waitlist"

    # 3. A house card button on the site.
    if house_name:
        house = next((h for h in records(stock) if str(h.get("title") or "").strip().lower() == house_name), None)
        if house is not None and house.get("community"):
            same_resort = [h for h in homes if h["community"] == house["community"]]
            if valid_record(house) and not waitlist:
                others = [h for h in same_resort if h["type"] != house.get("type")]
                return ([record_card(house)] + _one_per_type(others))[:limit]
            similar = [h for h in same_resort if h["type"] == house.get("type") and h["id"] != house.get("id")]
            if similar:
                return _per_record(similar)[:limit]
            return _per_record([h for h in same_resort if h["id"] != house.get("id")])[:limit]

    in_resort = [h for h in homes if h["community"] == community] if community else []

    # 4. Resort and type: every lot of that type, variants as cards. Each
    # matching record first gets its cheapest card (no type is crowded out by
    # the many lots of another), the places left go to the other lots by price.
    if community and types:
        matching = [h for h in in_resort if h["type"] in types]
        if matching:
            per_record = [_cheapest_first(variant_cards(home)) for home in matching]
            firsts = _cheapest_first([cards[0] for cards in per_record])[:limit]
            rest = _cheapest_first([card for cards in per_record for card in cards[1:]])
            return _cheapest_first(firsts + rest[: max(limit - len(firsts), 0)])
        return _per_record(in_resort)[:limit]

    # 5. Resort only: one card per record.
    if community:
        return _per_record(in_resort)[:limit]

    # 6. Type only: both resorts, one card per record, balanced.
    if types:
        matching = [h for h in homes if h["type"] in types]
        return _balanced(_group(matching), limit)

    # 7. Nothing: the cheapest records of each resort, balanced.
    return _balanced(_group(homes), limit)


def _group(homes):
    groups = {}
    for card in _per_record(homes):
        groups.setdefault(card.community, []).append(card)
    return groups


def other_community(stock, payload, communities_shown, homes_shown):
    """The resort for "Show other coast": not the quiz one / not the one shown;
    with both (or none) shown, the one with fewer cards shown."""
    present = sorted({h["community"] for h in usable(stock)} | set(COMMUNITIES))
    asked = str((payload or {}).get("community_slug") or "").strip()
    if asked:
        candidates = [c for c in present if c != asked]
    else:
        shown = [c for c in (communities_shown or []) if c in present]
        candidates = [c for c in present if c not in shown] or present
    if not candidates:
        return None
    counts = {}
    for card_id in homes_shown or []:
        card = find_card(stock, card_id)
        if card is not None:
            counts[card.community] = counts.get(card.community, 0) + 1
    return sorted(candidates, key=lambda c: (counts.get(c, 0), c))[0]


def pick_other(stock, community, limit=scenario.CARDS_MAX):
    return _per_record([h for h in usable(stock) if h["community"] == community])[:limit]


# ---------------------------------------------------------------------- texts


def _thousands(value):
    return f"{int(value):,}"


def _has_digit(text):
    return any(ch.isdigit() for ch in text or "")


def card_fields(card, carousel):
    """The card placeholders (spec addendum B): resort_short / bua /
    garden_or_plot from card_overrides[id] first, else from the stock; a lot
    with a label shows its own garden (" + <label>")."""
    home = card.home
    overrides = carousel.get("card_overrides") or {}
    override = {}
    for key in (home["id"], card.card_id):  # a variant key is more specific
        value = overrides.get(key)
        if isinstance(value, dict):
            override.update({k: v for k, v in value.items() if isinstance(v, str) and not scenario.is_comment(k)})
    names = carousel.get("resort_names") or {}
    garden = str(home.get("garden") or "").strip()
    garden_or_plot = " + " + garden if _has_digit(garden) else ""
    months = home.get("keys_months")
    if isinstance(months, int) and not isinstance(months, bool) and months == 0:
        handover = str(carousel.get("handover_ready") or "")
    elif isinstance(months, int) and not isinstance(months, bool) and months > 0:
        handover = scenario.render(str(carousel.get("handover_months") or ""), {"months": months})
    else:
        handover = ""
    fields = {
        "title": home["title"].strip(),
        "resort_short": str(names.get(home["community"]) or ""),
        "bua": str(home.get("area") or "").strip(),
        "garden_or_plot": garden_or_plot,
        "handover_short": handover,
        "usd": _thousands(card.usd) if card.usd else None,
        "omr": _thousands(card.omr) if card.omr else None,
    }
    fields.update({key: override[key] for key in scenario.OVERRIDE_FIELDS if key in override})
    # A lot's own garden (variant label) beats the record's override range;
    # only an override keyed by the lot itself (<id>~<n>) beats the label.
    if card.label:
        lot_override = overrides.get(card.card_id) if card.variant is not None else None
        if not (isinstance(lot_override, dict) and isinstance(lot_override.get("garden_or_plot"), str)):
            fields["garden_or_plot"] = " + " + card.label
    return fields


def card_body(card, carousel):
    """(text, problem): the card text and '' or why it cannot be sent (over
    160 chars / 2 line breaks, a missing value). Never cut silently."""
    template = carousel.get("card_body_exact" if card.exact else "card_body_from") or ""
    try:
        text = scenario.tidy_card_text(scenario.render(template, card_fields(card, carousel)))
    except scenario.Misconfigured as exc:
        return "", str(exc)
    if len(text) > scenario.CARD_BODY_MAX:
        return text, f"card {card.card_id}: {len(text)} chars, max {scenario.CARD_BODY_MAX}"
    if text.count("\n") > scenario.CARD_NEWLINES_MAX:
        return text, f"card {card.card_id}: more than {scenario.CARD_NEWLINES_MAX} line breaks"
    return text, ""


def plan_fields(card, carousel):
    """Placeholders of the plan / plan_missing nodes: the card's own fields
    (a lot: its garden and exact price), home_label and the record's
    release_line / release_detail ('' if the record has none) and price_from."""
    fields = card_fields(card, carousel)
    fields["home_label"] = home_label(card, carousel)
    for key in ("release_line", "release_detail"):
        value = card.home.get(key)
        fields[key] = value.strip() if isinstance(value, str) else ""
    # A "from" price (a type or release) gets the configured word before it; a
    # lot or a record with one price gets nothing (no "From" before an exact price).
    word = carousel.get("price_from_word")
    fields["price_from"] = "" if card.exact or not isinstance(word, str) else word
    return fields


def home_label(card, carousel):
    template = carousel.get("home_label") or scenario.DEFAULT_HOME_LABEL
    return scenario.tidy_card_line(scenario.render(template, card_fields(card, carousel)))


def price_line(card):
    """For the journal (Russian side, not a customer text): '$294,862'."""
    return f"${_thousands(card.usd)}" if card.usd else "—"
