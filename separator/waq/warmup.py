"""The warmup dialogue after "Yes" (flows with WaqFlow.warmup_enabled only).

Without warmup a qualified lead is closed: the bot says reply_qual and stops.
With it the bot keeps talking inside the WhatsApp 24 h window:

  start      carousel of homes for the quiz answers (homes.py), then the
             `bridge` node after bridge_delay_seconds if the customer is silent;
  buttons    nodes of the script (scenario.py) and the actions @call, @slot,
             @asap, @stop, @other_coast, @human; card buttons "PDF & floor
             plan" (plan image / document) and "Book a call" (form);
  call       any call button (@call, a card's "Book a call"): the call node
             asks when suits (its buttons by the customer's local hour:
             day_buttons), then the deal goes to the manager (stage,
             responsible, comment, people, the call note), once per
             dialogue, whether or not the answer could be sent. The answer
             (a time button, @asap, a typed day and time) books: the second
             comment and notification, the answer node, the bot is out;
  form       a WhatsApp Flow answer (nfm_reply) books a call: the bot is out;
  free text  an answer by the model from the flow's facts (agent.py), or
             `holding` + a person is notified; with the model off, a day and
             time typed right after the call fallback books the call;
  nudge      one node to the silent ones before the window closes, in the
             customer's daytime (run_schedule, nudge_moment);
  operator   a person wrote in the open line: the bot is out (hooks).

Rules shared with the rest of waq:
- every text a customer sees comes from the flow (script, reply_stop), never
  from here; the Russian strings below are deal comments and notifications;
- every send runs under the dialogue's row lock and re-checks right before the
  request: flow switches, test numbers, stop list, dialogue state, the 24 h
  window (counted from the customer's latest message, minus 5 minutes);
- a once-only message (bridge, nudge) is claimed and committed BEFORE its
  request and never repeated, whatever happens to the request;
- the journal is written after the commit (journal.py), the operator sees each
  message in the open line (tasks._show_in_open_line);
- Graph errors are recorded and alerted, never retried.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from . import alerts, homes, journal, localtime, notify, scenario
from .models import WaqDialogue, WaqEvent, WaqLead, WaqMessage, WaqPhone, WaqSettings

logger = logging.getLogger("django")

WINDOW = timedelta(hours=24)
# A message is not attempted this close to the end of the window: Meta answers
# 200 with an id and rejects it later (131047), the customer gets nothing.
WINDOW_MARGIN = timedelta(minutes=5)
NUDGE_MAX_PER_RUN = 20
# The nudge goes in the first schedule run (every 5 minutes) within this lead
# of its moment (nudge_moment), never after it.
NUDGE_LEAD = timedelta(minutes=20)
NUDGE_WAIT = "wait"
NUDGE_DUE = "due"
NUDGE_MISSED = "missed"
NUDGE_MISSED_STEP = "nudge_missed"
LAST_BUTTONS_MAX = 12
HISTORY_MESSAGES = 12

# Inbound types the bot does not read: nothing to the customer, a person looks.
MEDIA_TYPES = ("image", "audio", "voice", "video", "document", "sticker", "location", "contacts")
# Not a message written by the customer: ignored (as in process_reply).
NOT_AN_ANSWER_TYPES = ("reaction", "system", "request_welcome", "unsupported")
# A whole message equal to one of these (case and spaces ignored) is a stop.
STOP_MESSAGES = ("stop", "unsubscribe")
# The honest "yes, automated" node without the model: a question about a bot.
BOT_QUESTION = re.compile(r"\b(bot|robot|ai|artificial|human|real person)\b|бот", re.IGNORECASE)

# A day and time typed right after the call fallback ("reply here with a day
# and time"), model off. Only a text that names a day or a time is taken as
# the call request: {slot} is quoted back to the customer in booked_slot, and
# a question there ("What is the payment plan?") goes to free_text (holding +
# a person). Days, parts of the day and clock times count always ...
_WEEKDAYS = (
    r"mon|monday|tue|tues|tuesday|wed|weds|wednesday|thu|thur|thurs|thursday|fri|friday|sat|saturday|sunday"
)
TIME_SURE = re.compile(
    r"\b(?:today|tonight|tomorrow|tmrw|tmr|morning|afternoon|evening|noon|midday|lunch\s*time|after\s+lunch"
    r"|now|right\s+now|" + _WEEKDAYS + r")\b"
    r"|\b\d{1,2}\s*:\s*\d{2}\b"  # 10:30
    r"|\b\d{1,2}\.(?:00|15|30|45)\b"  # 15.00 (not a price like 1.25)
    r"|\b\d{1,2}\s*(?:am|pm|a\.m\.|p\.m\.|h|hrs|o'?clock)(?![a-z])"  # 3pm, 10 am, 15h
    r"|\b(?:at|after|before|around|from|between|till|until|by)\s+\d{1,2}\b(?!\s*(?:bed|br|bhk|%|k\b|m\b))"
    r"|сегодня|завтра|послезавтра|\bутр|\bдн[её]м\b|вечер|понедельник|вторник|\bсред[ау]\b|четверг|пятниц|суббот"
    r"|воскресень|\bв\s+\d{1,2}\b|\bпосле\s+\d{1,2}\b|\d{1,2}\s*час",
    re.IGNORECASE,
)
# ... dates, weeks and "any time" only in a text that is not a question
# ("Can I resell it at any time?", "Is it ready by March?").
TIME_MAYBE = re.compile(
    r"\b(?:january|february|march|april|june|july|august|september|october|november|december"
    r"|jan|feb|apr|jun|jul|aug|sep|sept|oct|nov|dec|week|weekend|weekdays?|any\s*time|whenever|asap)\b"
    r"|\b\d{1,2}(?:st|nd|rd|th)\b|\b\d{1,2}/\d{1,2}\b|\bin\s+(?:an?|\d{1,2})\s+(?:hours?|days?)\b"
    r"|января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря|недел|выходн",
    re.IGNORECASE,
)
# A {slot} that names its own time zone: booked_slot_own_tz (no "({tz})"
# after it), if the script has that node. "any time", "lunch time" are not zones.
_ZONE_PLACES = (
    r"uk|british|britain|england|london|dubai|uae|emirates|abu\s+dhabi|oman|omani|muscat|gulf|saudi|riyadh|qatar"
    r"|doha|india|indian|moscow|russia|russian|europe|european|paris|berlin|rome|cyprus|eastern|western|central"
    r"|pacific|mountain|us|usa|new\s+york|ny|singapore|hong\s+kong|local|my|your|our"
)
TZ_NAMED = re.compile(
    r"\b(?:" + _ZONE_PLACES + r")\s+time\b"
    r"|\b(?:gmt|utc|bst|cet|cest|eet|eest|est|edt|pst|pdt|cdt|msk|gst|ist|sgt)\b"
    r"|\b(?:dubai|london|uae|oman|muscat|moscow|uk)\b"
    r"|мск|по\s+москв|по\s+дуба|по\s+оаэ|по\s+оман|по\s+лондон|\bпо\s+\w+\s+времени",
    re.IGNORECASE,
)
# A whole typed message equal to one of these (case, outer spaces and
# punctuation aside) after the call node is the "As soon as possible" button:
# booked_asap. "now" inside a longer text ("now is not good, tomorrow 3pm")
# is an ordinary typed time.
ASAP_TYPED = ("now", "right now", "asap", "as soon as possible")
_ASAP_EDGES = re.compile(r"^[\s\W_]+|[\s\W_]+$")


def is_asap(text):
    words = re.sub(r"\s+", " ", _ASAP_EDGES.sub("", (text or "").lower()))
    return words in ASAP_TYPED


# A {slot} longer than this (or cut) is not repeated: booked_slot_long.
SLOT_SHORT_MAX = 40
# "Not now", "not right now", "not yet", "maybe later": a no, taken out of
# the text before it is read ("Not now, Thursday 3pm" is still a time).
NOT_A_TIME = re.compile(
    r"\bnot\s+(?:right\s+)?now\b|\bnot\s+(?:yet|ready|interested)\b|\bno\s+thanks?\b"
    r"|\bmaybe\s+later\b|\bне\s+сейчас\b|\bпока\s+нет\b|\bне\s+готов",
    re.IGNORECASE,
)
# {slot} sits inside *bold* in booked_slot: one line, no WhatsApp markup, short.
SLOT_MAX = 80
SLOT_SAID_MAX = 500  # the customer's own words in the booking and the comment
_SLOT_MARKUP = re.compile(r"[*_~`]")

# Deal comments and notifications (for people, in Russian).
COMMENT_FALLBACK = "AI: карусель не собрана"
COMMENT_MEDIA = "AI: медиа в диалоге · посмотреть вручную"
COMMENT_NO_AFTER_QUAL = "AI: клиент нажал «нет» после квала · посмотреть вручную"
COMMENT_STOP = "AI: клиент попросил больше не писать"
COMMENT_BOOKED = "AI: ЗАПИСЬ НА ЗВОНОК"
CALL_REQUESTED = "клиент попросил звонок"
CALL_NO_TIME = "время не назвал"
CALL_TIME = "время"
CALL_TIME_CHOSEN = "клиент выбрал время"
CALL_LOCAL_NOW = "у клиента сейчас"
COMMENT_OPERATOR_FIRST = "AI: оператор уже пишет клиенту · прогрев не начат"
COMMENT_LATE = "AI: КВАЛ, окно 24 ч закрыто · прогрев не начат"
WINDOW_CLOSED = "24 h window closed"
NOTICE_HUMAN = "AI: клиент просит ответить в чате"
NOTICE_MISCONFIGURED = "AI: прогрев — сообщение не отправлено, ошибка настройки сценария"
NOTICE_NO_OTHER_COAST = "AI: прогрев — нет домов второго курорта"
NOTICE_OTHER_COAST_HIDDEN = "AI: прогрев — второй курорт не показан (заявка со страницы курорта)"
BOOKED_NOT_UPDATED = "запись есть, стадия не изменена"
FORM_TEXT = "форма отправлена"
SAID_LABEL = "клиент написал"

# _dialogue_send() outcomes.
SENT = "sent"
BLOCKED = "blocked"
FAILED = "failed"
MISCONFIGURED = "misconfigured"


@dataclass
class Message:
    payload: dict
    readable: str  # journal + open line (what the customer saw, plus [buttons])
    msg_type: str
    buttons: list = field(default_factory=list)  # [{"id", "title", "node"}]
    cards: list = field(default_factory=list)  # homes.Card of a carousel / single
    node: str = ""  # the script node sent ('' for a carousel, attachment, model answer)


@dataclass
class Outcome:
    status: str
    detail: str = ""
    message: Message | None = None

    @property
    def sent(self):
        return self.status == SENT


@dataclass
class Context:
    dialogue: WaqDialogue
    lead: WaqLead
    flow: object
    script: dict
    cfg: WaqSettings
    caption_values: dict = field(default_factory=dict)  # {other_resort} for a one-home other coast
    now: object = None  # the moment the message is built for (dry run); None = clock()


def clock():
    """Now, for what depends on the customer's local time (the call node's
    buttons, "у клиента сейчас"); tests and the dry run set the moment."""
    return timezone.now()


def _queue(task, args, countdown=None):
    """Queue one of our tasks from the worker (argument reprs redacted: they
    may carry the customer's text)."""
    options = {"argsrepr": "(redacted)", "kwargsrepr": "{}"}
    if countdown:
        options["countdown"] = countdown
    task.apply_async(args=args, **options)


def _tasks():
    from . import tasks

    return tasks


def _event(lead, kind, **data):
    try:
        WaqEvent.objects.create(lead=lead, kind=kind, data={"deal_id": getattr(lead, "deal_id", None), **data})
    except Exception as exc:
        logger.error("waq: could not record %s: %s", kind, type(exc).__name__)


def hooks_operator_wrote(phone, since, ignore_ids):
    from . import hooks

    return hooks.operator_messages_since(phone, since, ignore_ids)


def _settings():
    return (
        WaqSettings.objects.select_related("phone", "phone__waba", "phone__line", "phone__line__portal")
        .filter(pk=WaqSettings.SINGLETON_PK)
        .first()
    ) or WaqSettings.load()


# ---------------------------------------------------------------- placeholders


def zone_name(phone, payload=None):
    """The IANA name of the customer's zone (localtime.client_timezone: the
    lead's client_timezone, else the number's country, else Asia/Dubai)."""
    return getattr(localtime.client_timezone(phone, payload), "key", "") or localtime.DEFAULT_TZ


# A zone named by its country, not its city (Oman's zone: "Oman time", not
# "Muscat time" - the capital is not where every Omani customer lives).
ZONE_NAMES = {"Asia/Muscat": "Oman"}


def tz_label(script, phone, payload=None):
    """{tz}: the short city of the customer's time zone (zone_name: the
    browser's zone from the lead, else by the number's country code) - the
    last part of the IANA name, "_" as spaces ("America/Argentina/Buenos_Aires"
    -> "Buenos Aires") - through the script's tz_label (just "{city}" if not
    set: any wording around it belongs to the script)."""
    key = zone_name(phone, payload)
    city = ZONE_NAMES.get(key) or key.split("/")[-1].replace("_", " ")
    template = script.get("tz_label") if isinstance(script.get("tz_label"), str) else "{city}"
    return scenario.render(template, {"city": city})


def _base_values(ctx):
    """Every node: the script's phrases, {tz} and the stock's prices
    ({usd_<id>}..., homes.stock_values)."""
    return {
        **scenario.phrases(ctx.script, entry_of(ctx.lead)),
        **homes.stock_values(ctx.flow.warmup_homes),
        "tz": tz_label(ctx.script, ctx.lead.phone, ctx.lead.payload),
    }


def entry_of(lead):
    """The lead's entry (scenario.entry): its quiz page's community_slug, ''
    for the home page."""
    return scenario.entry(getattr(lead, "payload", None))


def other_coast_shown(payload):
    """The other resort may be offered ("See other resort", other_coast_caption)
    only to a lead from the home page: one from a resort's page may not know
    the other resort, and it is never named to them."""
    return not scenario.entry(payload)


def _card_values(ctx, card):
    carousel = scenario.carousel(ctx.script)
    values = homes.card_fields(card, carousel)
    values["home_label"] = homes.home_label(card, carousel)
    return values


# --------------------------------------------------------------- message build


SEEN_NODES_MAX = 50


NOTREADY = "notready"


def _notready_title(script):
    """The title the script gives a button to `notready` ('' if none)."""
    for node in scenario.nodes(script).values():
        for button in node.get("buttons") or []:
            if isinstance(button, dict) and button.get("go") == NOTREADY and button.get("title"):
                return button["title"]
    return ""


def buttons_for_now(node, phone, payload=None, moment=None):
    """(node, tag): a node with day_buttons gets them as its `buttons` while
    the customer's local hour is in [from_hour, to_hour) - tag "d" - else
    keeps its own - tag "n"; a node without them: (node, '')."""
    day = node.get(scenario.DAY_BUTTONS) if isinstance(node, dict) else None
    if not isinstance(day, dict):
        return node, ""
    zone = localtime.client_timezone(phone, payload)
    hour = (moment or clock()).astimezone(zone).hour
    if day.get("from_hour", 0) <= hour < day.get("to_hour", 0):
        return {**node, "buttons": day.get("buttons") or []}, scenario.DAY_TAG
    return node, scenario.NIGHT_TAG


def _reply_buttons(node_id, node, dialogue=None, script=None, entry="", tag=""):
    """The node's buttons for this dialogue (`node` as resolved for the
    lead's entry): a topic already read (or this node itself) gives its place
    to the first unread topic of the entry's bridge, or is dropped; "Show
    other coast" is dropped once both resorts were shown, and always for a
    lead from a resort's page. For such a lead, a read topic with no unread
    one left gives its place to "Not ready yet" (if the node has none yet).
    A button keeps its index in the node (an @slot title is read by it)."""
    script = script or {}
    seen = set(getattr(dialogue, "seen_nodes", None) or []) | {node_id}
    both_shown = len(set(getattr(dialogue, "communities_shown", None) or [])) >= 2
    topic_list = scenario.topics(script, entry)
    topic_ids = {go for go, _title in topic_list}
    raw = [b for b in node.get("buttons") or [] if isinstance(b, dict)]
    taken = {b["go"] for b in raw}
    result = []
    for index, button in enumerate(raw):
        go, title = button["go"], button["title"]
        if go == scenario.ACTION_OTHER_COAST and (both_shown or entry):
            continue
        if go in topic_ids and go in seen:
            unread = next(((t, n) for t, n in topic_list if t not in seen and t not in taken), None)
            if unread is None:
                notready = _notready_title(script) if entry else ""
                if not notready or NOTREADY in taken or NOTREADY not in scenario.nodes(script):
                    continue
                unread = (NOTREADY, notready)
            go, title = unread
            taken.add(go)
        result.append({"id": scenario.go_button_id(go, index, tag), "title": title, "node": node_id})
    return result


def _interactive_buttons(text, buttons, header=None):
    interactive = {
        "type": "button",
        "body": {"text": text},
        "action": {
            "buttons": [{"type": "reply", "reply": {"id": b["id"], "title": b["title"]}} for b in buttons]
        },
    }
    if header:
        interactive["header"] = header
    return interactive


def _to(ctx):
    return ctx.lead.phone.lstrip("+")


def _readable(text, buttons):
    line = journal.button_line([b["title"] for b in buttons])
    return f"{text}\n{line}" if line else text


def form_available(flow, phone):
    """The WhatsApp Flow can be sent: an id and a screen (Meta requires
    flow_action_payload.screen for navigate), and a draft only to test numbers."""
    if not (flow.warmup_call_flow_id or "").strip() or not (flow.warmup_call_flow_screen or "").strip():
        return False
    if flow.warmup_call_flow_mode == "draft":
        return phone in flow.test_phone_list()
    return True


def node_message(ctx, node_id, values=None, tidy=False):
    """The node as a WhatsApp message: a form (flow_cta, if the form can be
    sent; else its fallback node), buttons, or a plain text. Raises
    Misconfigured (missing node, empty text, unfilled placeholder, limits).
    tidy: a node filled with card fields whose values may be empty (plan,
    plan_missing) loses dangling separators, double spaces, empty lines."""
    entry = entry_of(ctx.lead)
    all_nodes = scenario.entry_nodes(ctx.script, entry)
    node = all_nodes.get(node_id)
    if node is None:
        raise scenario.Misconfigured(f"node {node_id} is missing")
    values = {**_base_values(ctx), **(values or {})}
    if node.get("flow_cta"):
        if form_available(ctx.flow, ctx.lead.phone):
            return _flow_message(ctx, node_id, node, values)
        node_id = node.get("fallback")
        node = all_nodes.get(node_id)
        if node is None:
            raise scenario.Misconfigured("form fallback node is missing")
    text = scenario.render(node.get("text") or "", values).strip()
    if tidy:
        text = scenario.tidy_node_text(text)
    if not text and node_id == "stop_done":
        text = (ctx.flow.reply_stop or "").strip()
    if not text:
        raise scenario.Misconfigured(f"node {node_id}: empty text")
    if len(text) > scenario.BODY_MAX:
        raise scenario.Misconfigured(f"node {node_id}: {len(text)} chars after filling, max {scenario.BODY_MAX}")
    node, tag = buttons_for_now(node, ctx.lead.phone, ctx.lead.payload, ctx.now)
    buttons = _reply_buttons(node_id, node, ctx.dialogue, ctx.script, entry, tag)
    if buttons:
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": _to(ctx),
            "type": "interactive",
            "interactive": _interactive_buttons(text, buttons),
        }
        return Message(payload, _readable(text, buttons), "interactive", buttons, node=node_id)
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _to(ctx),
        "type": "text",
        "text": {"body": text},
    }
    return Message(payload, text, "text", node=node_id)


def _flow_message(ctx, node_id, node, values):
    text = scenario.render(node.get("text") or "", values).strip()
    if not text:
        raise scenario.Misconfigured(f"node {node_id}: empty text")
    flow = ctx.flow
    parameters = {
        "flow_message_version": "3",
        "flow_id": flow.warmup_call_flow_id.strip(),
        "flow_cta": node["flow_cta"],
        "flow_action": "navigate",
        "flow_token": f"waq:{ctx.dialogue.id}",
    }
    action_payload = {"screen": flow.warmup_call_flow_screen.strip()}
    data = flow_data(ctx)
    if data:
        action_payload["data"] = data
    parameters["flow_action_payload"] = action_payload
    if flow.warmup_call_flow_mode == "draft":
        parameters["mode"] = "draft"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _to(ctx),
        "type": "interactive",
        "interactive": {"type": "flow", "body": {"text": text}, "action": {"name": "flow", "parameters": parameters}},
    }
    return Message(payload, f"{text}\nФорма: [{node['flow_cta']}]", "interactive", node=node_id)


FLOW_DATA_DAYS_AHEAD = 14


def flow_data(ctx, today=None):
    """flow_action_payload.data from the script's flow_data: strings get
    {tz}, {min_date} (tomorrow) and {max_date} (+14 days), YYYY-MM-DD in the
    customer's time zone; lists and numbers go as they are."""
    raw = ctx.script.get("flow_data") if isinstance(ctx.script.get("flow_data"), dict) else {}
    if not raw:
        return {}
    zone = localtime.client_timezone(ctx.lead.phone, ctx.lead.payload)
    today = today or timezone.now().astimezone(zone).date()
    values = {
        "tz": tz_label(ctx.script, ctx.lead.phone, ctx.lead.payload),
        "min_date": (today + timedelta(days=1)).isoformat(),
        "max_date": (today + timedelta(days=FLOW_DATA_DAYS_AHEAD)).isoformat(),
    }
    data = {}
    for key, value in raw.items():
        if scenario.is_comment(key):
            continue
        data[key] = scenario.render(value, values) if isinstance(value, str) else value
    return data


def usable_cards(ctx, cards):
    """(cards, problems): cards whose text fits Meta's limits, with their text."""
    carousel = scenario.carousel(ctx.script)
    good = []
    problems = []
    for card in cards:
        text, problem = homes.card_body(card, carousel)
        if problem:
            problems.append(problem)
        else:
            good.append((card, text))
    return good, problems


def _card_buttons(carousel, card):
    """The two card buttons; the plan button's title may differ by resort
    (button_pdf_by_resort): Meta asks only for the same number and type of
    buttons on every card of a carousel."""
    by_resort = carousel.get("button_pdf_by_resort") if isinstance(carousel.get("button_pdf_by_resort"), dict) else {}
    pdf_title = by_resort.get(card.community) or carousel["button_pdf"]
    return [
        {"id": f"{scenario.PDF_PREFIX}{card.card_id}", "title": pdf_title, "node": ""},
        {"id": f"{scenario.BOOK_PREFIX}{card.card_id}", "title": carousel["button_call"], "node": ""},
    ]


def carousel_message(ctx, cards_with_text, caption):
    carousel = scenario.carousel(ctx.script)
    cards = []
    for index, (card, text) in enumerate(cards_with_text):
        cards.append(
            {
                "card_index": index,
                "type": "button",
                "header": {"type": "image", "image": {"link": card.home["card_image"]}},
                "body": {"text": text},
                "action": {
                    "buttons": [
                        {"type": "quick_reply", "quick_reply": {"id": b["id"], "title": b["title"]}}
                        for b in _card_buttons(carousel, card)
                    ]
                },
            }
        )
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _to(ctx),
        "type": "interactive",
        "interactive": {"type": "carousel", "body": {"text": caption}, "action": {"cards": cards}},
    }
    listing = "; ".join(f"{card.title} — {homes.price_line(card)}" for card, _text in cards_with_text)
    return Message(payload, f"{caption}\nКарусель: {listing}", "interactive", cards=[c for c, _t in cards_with_text])


def single_text(ctx, card, caption_key="caption"):
    """The text of a one-home message. "matches directly" (single_caption)
    only when the home is what the answers asked for (caption_key "caption");
    the closest one: single_closest_caption if the script has it, else - as
    for the other coast - the carousel's caption for that case, then the
    card's own text. {price_from}: the configured word before a "from" price."""
    carousel = scenario.carousel(ctx.script)
    values = {**_card_values(ctx, card), "price_from": _price_from(carousel, card)}
    if caption_key == "caption" and is_type_card(card) and scenario.type_caption(ctx.script):
        # One home type with several lots, one "from" card: single_type_caption.
        values.update(homes.type_fields(card, carousel))
        template = carousel["single_type_caption"]
    elif caption_key == "caption":
        template = carousel["single_caption"]
    elif caption_key == "closest_caption" and (carousel.get("single_closest_caption") or "").strip():
        template = carousel["single_closest_caption"]
    else:
        body, problem = homes.card_body(card, carousel)
        if problem:
            raise scenario.Misconfigured(problem)
        caption = scenario.render(carousel.get(caption_key) or "", ctx.caption_values or {}).strip()
        return f"{caption}\n\n{body}".strip()
    return scenario.tidy_card_text(scenario.render(template, values)).strip()


def is_type_card(card):
    """A record's card (not one lot) whose record stands for more than one
    home (homes.homes_count: the lots' counts, else available_count)."""
    return card.variant is None and homes.homes_count(card.home) > 1


def _price_from(carousel, card):
    word = carousel.get("price_from_word")
    return "" if card.exact or not isinstance(word, str) else word


def single_message(ctx, card, media_id, caption_key="caption"):
    """One home: its image (as an uploaded JPEG; none if the upload failed),
    its text (single_text) and the two card buttons."""
    carousel = scenario.carousel(ctx.script)
    text = single_text(ctx, card, caption_key)
    if len(text) > scenario.BODY_MAX:
        raise scenario.Misconfigured(f"single_caption: {len(text)} chars, max {scenario.BODY_MAX}")
    buttons = _card_buttons(carousel, card)
    header = {"type": "image", "image": {"id": media_id}} if media_id else None
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": _to(ctx),
        "type": "interactive",
        "interactive": _interactive_buttons(text, buttons, header),
    }
    return Message(payload, _readable(text, buttons), "interactive", buttons, cards=[card])


# ------------------------------------------------------------------------ send


def _window_open(dialogue, now):
    return now < dialogue.last_inbound_at + WINDOW - WINDOW_MARGIN


def _blocked(dialogue, lead, flow, now, states, ignore_optout):
    """Why nothing may go out right now ('' = it may)."""
    if flow is None:
        return "no flow"
    if not flow.enabled:
        return "manual stop"
    if not flow.warmup_enabled:
        return "warmup off"
    if flow.test_restricted() and lead.phone not in flow.test_phone_list():
        return "not a test number"
    if dialogue.state not in states:
        return f"state {dialogue.state}"
    if not _window_open(dialogue, now):
        return WINDOW_CLOSED
    if not ignore_optout and WaqPhone.objects.filter(phone=lead.phone, opted_out=True).exists():
        return "stop list"
    return ""


def _remember_buttons(dialogue, buttons):
    if not buttons:
        return
    kept = [b for b in (dialogue.last_buttons or []) if b.get("id") not in {x["id"] for x in buttons}]
    dialogue.last_buttons = (list(buttons) + kept)[:LAST_BUTTONS_MAX]


def dialogue_send(dialogue_id, build, *, states=WaqDialogue.ANSWERING_STATES, ignore_optout=False, claim=None):
    """Build and send one message of the dialogue. Returns Outcome.

    `build(ctx)` returns a Message or raises scenario.Misconfigured. `claim(d)`
    (optional) returns '' and sets once-only fields on the locked dialogue, or
    a reason not to send: then the claim is committed before the request and
    never undone (bridge, nudge).
    """
    now = timezone.now()
    misconfigured = None
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().filter(pk=dialogue_id).first()
        if dialogue is None:
            return Outcome(BLOCKED, "no dialogue")
        lead = WaqLead.objects.select_related("flow").get(pk=dialogue.lead_id)
        flow = lead.flow if dialogue.flow_id else None
        reason = _blocked(dialogue, lead, flow, now, states, ignore_optout)
        if reason:
            _event(lead, WaqEvent.KIND_WARMUP, step="not sent", reason=reason)
            return Outcome(BLOCKED, reason)
        script = flow.warmup_script if isinstance(flow.warmup_script, dict) else {}
        problems = scenario.validate(script)
        cfg = WaqSettings.objects.select_related("phone", "phone__waba").get(pk=WaqSettings.SINGLETON_PK)
        ctx = Context(dialogue, lead, flow, script, cfg)
        message = None
        if problems:
            misconfigured = "invalid script: " + "; ".join(problems[:5])
        else:
            try:
                message = build(ctx)
            except scenario.Misconfigured as exc:
                misconfigured = str(exc)
        if misconfigured:
            _event(lead, WaqEvent.KIND_MISCONFIGURED, detail=misconfigured[:1000])
        else:
            if claim is not None:
                reason = claim(dialogue)
                if reason:
                    return Outcome(BLOCKED, reason)
            if cfg.phone is None or not cfg.phone.phone_id or not cfg.phone.waba_id:
                _event(lead, WaqEvent.KIND_REPLY_ERROR, error="warmup: no sender phone")
                return Outcome(FAILED, "no sender phone")
    if misconfigured:
        alerts.send_alert(f"warmup message not sent (deal {lead.deal_id}): {misconfigured[:300]}")
        notify.notify(lead, notify.KIND_WARMUP, f"{NOTICE_MISCONFIGURED} · {misconfigured[:300]}")
        return Outcome(MISCONFIGURED, misconfigured)

    # The request, holding the dialogue row again: a state change in between
    # (operator, stop, booking) wins - nothing is sent.
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().get(pk=dialogue_id)
        lead = WaqLead.objects.select_related("flow").get(pk=dialogue.lead_id)
        flow = lead.flow if dialogue.flow_id else None
        reason = _blocked(dialogue, lead, flow, timezone.now(), states, ignore_optout)
        if reason:
            _event(lead, WaqEvent.KIND_WARMUP, step="not sent", reason=reason)
            return Outcome(BLOCKED, reason)
        from .gate import post_message, wamid_of

        try:
            response = post_message(cfg.phone, message.payload)
        except Exception as exc:
            logger.error("waq: warmup message failed for deal %s: %s", lead.deal_id, alerts.error_brief(exc))
            _event(lead, WaqEvent.KIND_REPLY_ERROR, error=f"warmup: {str(exc)[:500]}")
            failed_deal = lead.deal_id
            message_failed = True
        else:
            message_failed = False
            wamid = wamid_of(response)
            dialogue.last_out_at = timezone.now()
            dialogue.last_node = (message.node or "")[:64]
            update = ["last_out_at", "last_node"]
            if message.node and message.node not in (dialogue.seen_nodes or []):
                dialogue.seen_nodes = (list(dialogue.seen_nodes or []) + [message.node])[-SEEN_NODES_MAX:]
                update.append("seen_nodes")
            if message.buttons:
                _remember_buttons(dialogue, message.buttons)
                update.append("last_buttons")
            dialogue.save(update_fields=update)
            journal.record_dialogue(lead, message.readable, wamid, message.msg_type)
    if message_failed:
        alerts.send_alert(f"warmup message send failed, not retried (deal {failed_deal}): see reply_error")
        return Outcome(FAILED, "send error", message)
    _tasks()._show_in_open_line(_settings(), lead, message.readable)
    return Outcome(SENT, wamid or "", message)


def send_node(dialogue_id, node_id, values=None, **options):
    return dialogue_send(dialogue_id, lambda ctx: node_message(ctx, node_id, values), **options)


# ----------------------------------------------------------------- side effects


def _comment(lead, text):
    _tasks()._timeline_comment(_settings(), lead, text)


def _open_line_note(lead, key):
    """A note for the operators in the open line (script openline_notes)."""
    try:
        flow = lead.flow if lead.flow_id else None
        text = scenario.note(flow.warmup_script if flow else {}, key)
        if text:
            _tasks()._show_in_open_line(_settings(), lead, text)
    except Exception as exc:
        logger.error("waq: open line note failed for deal %s: %s", lead.deal_id, type(exc).__name__)


def _set_state(dialogue_id, state, only_from=WaqDialogue.ANSWERING_STATES, **fields):
    """Move the dialogue to `state` (under its row lock) if it is still in one
    of `only_from`. Returns the locked-and-saved dialogue or None."""
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().filter(pk=dialogue_id).first()
        if dialogue is None or dialogue.state not in only_from:
            return None
        dialogue.state = state
        for name, value in fields.items():
            setattr(dialogue, name, value)
        dialogue.save(update_fields=["state", *fields])
        return dialogue


def _lead_payload(dialogue):
    """The lead's payload of a dialogue ({} without one): client_timezone."""
    lead = getattr(dialogue, "lead", None)  # no lead: RelatedObjectDoesNotExist is an AttributeError
    return lead.payload if lead is not None and isinstance(lead.payload, dict) else {}


def _lead(dialogue):
    return WaqLead.objects.select_related("flow").get(pk=dialogue.lead_id)


def _last_question(lead):
    row = (
        WaqMessage.objects.filter(lead=lead, direction=WaqMessage.DIRECTION_IN, msg_type="text")
        .exclude(text="")
        .order_by("-created_at", "-id")
        .first()
    )
    return row.text if row else ""


# ----------------------------------------------------------------------- start


def applies(lead):
    """The lead's flow runs the warmup for this number (lead row fresh)."""
    flow = lead.flow if lead.flow_id else None
    if flow is None or not flow.enabled or not flow.warmup_enabled:
        return False
    return not flow.test_restricted() or lead.phone in flow.test_phone_list()


def create_dialogue(lead, now, message_at=None):
    """In process_reply's transaction, next to state=qualified. The start and
    the 24 h window count from Meta's time of the "Yes" (never later than now)."""
    start_at = min(message_at, now) if message_at else now
    dialogue, _created = WaqDialogue.objects.get_or_create(
        lead=lead,
        defaults={
            "phone": lead.phone,
            "deal_id": lead.deal_id,
            "flow": lead.flow,
            "state": WaqDialogue.STATE_ACTIVE,
            "started_at": start_at,
            "last_inbound_at": start_at,
        },
    )
    return dialogue


def queue_start(dialogue_id, question):
    try:
        _queue(_tasks().warmup_start, [dialogue_id, question])
        return True
    except Exception as exc:
        logger.error("waq: warmup start not queued for dialogue %s: %s", dialogue_id, alerts.error_brief(exc))
        alerts.send_alert(f"warmup start not queued (dialogue {dialogue_id}): {alerts.error_brief(exc)}")
        return False


def _cards_for(ctx, cards):
    good, problems = usable_cards(ctx, cards)
    if problems:
        _event(ctx.lead, WaqEvent.KIND_MISCONFIGURED, detail="cards dropped: " + "; ".join(problems)[:900])
    return good


def _send_cards(dialogue_id, good, caption_key, caption_values=None):
    """A carousel (2+ cards) or the single-home message (1 card)."""
    media_id = ""
    if len(good) == 1:
        media_id = _jpeg_media_id(good[0][0].home.get("card_image"))

    def build(ctx):
        if len(good) == 1:
            ctx.caption_values = caption_values or {}
            return single_message(ctx, good[0][0], media_id, caption_key)
        caption = scenario.render(scenario.carousel(ctx.script)[caption_key], caption_values or {}).strip()
        return carousel_message(ctx, good, caption)

    return dialogue_send(dialogue_id, build)


def _jpeg_media_id(url):
    """Graph media id of the image as JPEG ('' on any failure). HTTP: never
    under a row lock."""
    if not url:
        return ""
    try:
        from . import media

        return media.jpeg_media_id(_settings().phone, url) or ""
    except Exception as exc:
        logger.error("waq: image upload failed: %s", alerts.error_brief(exc))
        return ""


def start(dialogue_id, question=None):
    """The first step after "Yes": carousel (or fallback), then the bridge or
    the answer to the customer's question. Runs on the waq worker."""
    dialogue = WaqDialogue.objects.filter(pk=dialogue_id).first()
    if dialogue is None or dialogue.state != WaqDialogue.STATE_ACTIVE or dialogue.carousel_wamid:
        return "not active"
    lead = _lead(dialogue)
    flow = lead.flow if dialogue.flow_id else None
    if flow is None:
        return "no flow"
    script = flow.warmup_script if isinstance(flow.warmup_script, dict) else {}
    if hooks_operator_wrote(lead.phone, dialogue.started_at, flow.operator_ignore_ids()):
        # A person already writes to the customer (before the dialogue existed,
        # so the operator hook found nothing to end): the bot does not start.
        if _set_state(dialogue_id, WaqDialogue.STATE_OPERATOR, operator_at=timezone.now()) is None:
            return "not active"
        _event(lead, WaqEvent.KIND_OPERATOR, step="operator wrote before the start")
        _comment(lead, COMMENT_OPERATOR_FIRST)
        return "operator"
    if not _window_open(dialogue, timezone.now()):
        return _late(dialogue, lead)
    if scenario.validate(script):
        return _fallback(dialogue, lead, "сценарий невалиден", question)
    problem = homes.stock_problem(flow.warmup_homes, flow.warmup_prices_max_age_days, timezone.localdate())
    good = []
    exact = True
    if not problem:
        ctx = Context(dialogue, lead, flow, script, None)
        cards, exact = homes.pick_with_match(
            flow.warmup_homes, lead.payload, scenario.max_cards(script), type_cards=scenario.type_caption(script)
        )
        good = _cards_for(ctx, cards)
        if not good:
            problem = homes.PROBLEM_NO_HOMES
    if problem:
        return _fallback(dialogue, lead, problem, question)

    outcome = _send_cards(dialogue_id, good, caption_key(script, exact))
    if outcome.status in (FAILED, MISCONFIGURED):
        return _fallback(dialogue, lead, "карусель не отправлена", question)
    if outcome.status == BLOCKED and outcome.detail == WINDOW_CLOSED:
        return _late(dialogue, lead)
    if not outcome.sent:
        return f"not sent: {outcome.detail}"
    cards = outcome.message.cards
    WaqDialogue.objects.filter(pk=dialogue_id).update(
        carousel_wamid=(outcome.detail or "")[:255],
        homes_shown=[card.card_id for card in cards],
        communities_shown=sorted({card.community for card in cards}),
    )
    _open_line_note(lead, "start")
    if question:
        free_text(dialogue_id, question)
        return "started, question answered"
    try:
        _queue(_tasks().warmup_bridge, [dialogue_id], countdown=scenario.bridge_delay(script))
    except Exception as exc:
        logger.error("waq: bridge not queued for dialogue %s: %s", dialogue_id, alerts.error_brief(exc))
    return "started"


def caption_key(script, exact):
    """closest_caption when no home matched every quiz answer (if set)."""
    if not exact and (scenario.carousel(script).get("closest_caption") or "").strip():
        return "closest_caption"
    return "caption"


def _late(dialogue, lead):
    """The "Yes" was handled when its 24 h window had (nearly) closed: nothing
    can be sent, not even reply_qual; people take over."""
    if _set_state(dialogue.id, WaqDialogue.STATE_FALLBACK) is None:
        return "silent"
    _event(lead, WaqEvent.KIND_WARMUP, step="late", reason=WINDOW_CLOSED)
    _comment(lead, COMMENT_LATE)
    notify.notify(lead, notify.KIND_WARMUP, f"{COMMENT_LATE} · {(lead.project or '').strip() or '—'}")
    return "late"


def _fallback(dialogue, lead, reason, question):
    """No carousel: the old answer (reply_qual / reply_qual_question), people lead."""
    from . import flows

    tasks = _tasks()
    # Claimed first, under the row lock: an operator or a stop in between wins
    # and the old answer is not sent.
    if _set_state(dialogue.id, WaqDialogue.STATE_FALLBACK) is None:
        return "silent"
    cfg = WaqSettings.load()
    effective = flows.effective(cfg, lead)
    text = ((effective.reply_qual_question if question else effective.reply_qual) or "").strip()
    status = tasks.REPLY_EMPTY
    if text:
        status = tasks._send_reply(lead.id, text, WaqLead.STATE_QUALIFIED)
        if status == tasks.REPLY_SENT:
            tasks._show_in_open_line(_settings(), lead, text)
    _event(lead, WaqEvent.KIND_WARMUP, step="fallback", reason=reason)
    _comment(lead, f"{COMMENT_FALLBACK}: {reason}")
    alerts.send_alert(f"warmup: carousel not built (deal {lead.deal_id}): {reason}")
    notify.notify(lead, notify.KIND_WARMUP, f"{COMMENT_FALLBACK}: {reason} · {(lead.project or '').strip() or '—'}")
    if question:
        notify.notify(lead, notify.KIND_QUESTION, notify.question_text(lead, question))
    _open_line_note(lead, "fallback")
    return "fallback"


def bridge(dialogue_id):
    """The bridge node, once, if the customer is still silent and active."""

    def claim(dialogue):
        if dialogue.bridge_sent_at is not None:
            return "bridge already sent"
        if dialogue.inbound_count or dialogue.state != WaqDialogue.STATE_ACTIVE:
            return "customer already answered"
        dialogue.bridge_sent_at = timezone.now()
        dialogue.save(update_fields=["bridge_sent_at"])
        return ""

    return send_node(dialogue_id, "bridge", claim=claim).status


# --------------------------------------------------------------------- inbound


def _seen(lead_id, message_id):
    """Already handled for this lead: by the dialogue (dialogue_in) or as a
    reply to the template (process_reply's `reply` event). Meta re-delivers
    webhooks: a second copy of the qualifying "Yes, how much..." (answered by
    warmup.start) or of a button tap must not be answered again."""
    return WaqEvent.objects.filter(
        lead_id=lead_id,
        kind__in=(WaqEvent.KIND_DIALOGUE_IN, WaqEvent.KIND_REPLY),
        data__message_id=message_id,
    ).exists()


def process(dialogue_id, message, journaled=False):
    """One inbound message of a dialogue (queued by the hook, or handed over by
    process_reply when the lead was qualified in between: then `journaled`
    if it already wrote the journal row).

    The duplicate check runs under the dialogue's row lock before any effect,
    the journal included; it covers both ways in (hook and hand-over)."""
    message = message if isinstance(message, dict) else {}
    message_id = message.get("id")
    if not message_id:
        return "no message id"
    dialogue = WaqDialogue.objects.filter(pk=dialogue_id).first()
    if dialogue is None:
        return "no dialogue"
    if _seen(dialogue.lead_id, message_id):
        return "duplicate"
    lead = _lead(dialogue)

    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().get(pk=dialogue_id)
        if _seen(dialogue.lead_id, message_id):
            return "duplicate"
        WaqEvent.objects.create(
            lead_id=dialogue.lead_id,
            kind=WaqEvent.KIND_DIALOGUE_IN,
            data={"deal_id": dialogue.deal_id, "message_id": message_id, "type": message.get("type")},
        )
        dialogue.last_inbound_at = timezone.now()
        dialogue.inbound_count += 1
        dialogue.save(update_fields=["last_inbound_at", "inbound_count"])
        state = dialogue.state
        if not journaled:
            journal.record_inbound(lead, message)  # written after this commit
    if state not in WaqDialogue.ANSWERING_STATES:
        return f"silent: {state}"
    return _dispatch(dialogue, lead, message)


TYPED_BUTTON_PREFIXES = (scenario.GO_PREFIX, scenario.PDF_PREFIX, scenario.BOOK_PREFIX)


def match_button(last_buttons, text):
    """The id of a remembered button whose title is the typed text (case and
    outer spaces aside, newest first): node buttons, and the two card buttons
    of a one-home message (a carousel's are not remembered: several cards
    share a title)."""
    lowered = (text or "").strip().lower()
    if not lowered:
        return None
    for button in last_buttons or []:
        if str(button.get("title") or "").strip().lower() == lowered and str(button.get("id", "")).startswith(
            TYPED_BUTTON_PREFIXES
        ):
            return button["id"]
    return None


def looks_like_time(text):
    """The text names a day or a time (TIME_SURE: "call me now" too), or a
    date while not being a question (TIME_MAYBE: "Can I move in next week?"
    is not a time); a "not now" is no time (NOT_A_TIME, taken out first)."""
    text = NOT_A_TIME.sub(" ", text or "")
    if TIME_SURE.search(text):
        return True
    return "?" not in text and bool(TIME_MAYBE.search(text))


def clean_slot(text):
    """The typed day and time as {slot}: WhatsApp markup (* _ ~ `) removed,
    one line, no list or quote mark in front, no trailing punctuation (but
    "p.m."), at most SLOT_MAX chars cut at a word with "…"."""
    line = _SLOT_MARKUP.sub("", text or "")
    line = re.sub(r"\s+", " ", line).strip()
    line = re.sub(r"^[\s\-–—•>]+", "", line)
    line = re.sub(r"[\s,;:!?]+$", "", line)
    if not re.search(r"\b[ap]\.m\.$", line, re.IGNORECASE):
        line = re.sub(r"[\s.,;:!?]+$", "", line)
    if len(line) > SLOT_MAX:
        cut = line[: SLOT_MAX - 1]
        if " " in cut:
            cut = cut[: cut.rfind(" ")]
        line = cut.rstrip(" ,;:-–—(") + "…"
    return line


def wants_slot(flow, last_node):
    """A typed text now may be the day and time: the bot's latest message was
    a node asking for one and the model is off (with the model on, it reads
    the time itself: agent.ACTION_BOOK)."""
    if flow is None or flow.warmup_llm_enabled or not last_node:
        return False
    script = flow.warmup_script if isinstance(flow.warmup_script, dict) else {}
    return last_node in scenario.slot_ask_nodes(script)


TYPED_STOP = "stop"
TYPED_BUTTON = "button"
TYPED_SLOT = "slot"
TYPED_ASAP = "asap"
TYPED_TEXT = "text"


def read_typed(text, last_buttons, slot_wanted):
    """A typed message, in this order: a stop word; a button title (the tap);
    if slot_wanted, "now" / "asap" as the whole message (is_asap), then a day
    and time that is not a question about a bot. Returns (TYPED_STOP, ''),
    (TYPED_BUTTON, button id), (TYPED_ASAP, {slot}), (TYPED_SLOT, {slot}) or
    (TYPED_TEXT, '') = free_text (the bot node, holding or the model)."""
    if re.sub(r"\s+", "", text or "").lower() in STOP_MESSAGES:
        return TYPED_STOP, ""
    matched = match_button(last_buttons, text)
    if matched:
        return TYPED_BUTTON, matched
    if slot_wanted and is_asap(text):
        return TYPED_ASAP, clean_slot(text)
    if slot_wanted and not BOT_QUESTION.search(text or "") and looks_like_time(text):
        slot = clean_slot(text)
        if slot:
            return TYPED_SLOT, slot
    return TYPED_TEXT, ""


def _dispatch(dialogue, lead, message):
    from . import classify

    mtype = message.get("type")
    payload = str(message.get("payload") or "").strip()
    text = classify.message_text(message)

    if payload == scenario.FORM_PAYLOAD:
        return booking_form(dialogue.id, message.get("form") or {})
    if payload == classify.PAYLOAD_YES:
        return "repeated yes"
    if payload == classify.PAYLOAD_NO:
        _comment(lead, COMMENT_NO_AFTER_QUAL)
        notify.notify(lead, notify.KIND_WARMUP, f"{COMMENT_NO_AFTER_QUAL} · {(lead.project or '').strip() or '—'}")
        return "no after qualification"
    if payload.startswith(TYPED_BUTTON_PREFIXES):
        return tap(dialogue.id, payload, text)
    if mtype in MEDIA_TYPES:
        _comment(lead, COMMENT_MEDIA)
        notify.notify(lead, notify.KIND_UNCLEAR, f"{COMMENT_MEDIA} · {(lead.project or '').strip() or '—'}")
        return "media"
    if mtype in NOT_AN_ANSWER_TYPES or not text:
        return "ignored"
    slot_wanted = wants_slot(lead.flow if lead.flow_id else None, dialogue.last_node)
    kind, value = read_typed(text, dialogue.last_buttons, slot_wanted)
    if kind == TYPED_STOP:
        return action(dialogue.id, scenario.ACTION_STOP)
    if kind == TYPED_BUTTON:
        return tap(dialogue.id, value, text)
    if kind == TYPED_ASAP:
        _event(lead, WaqEvent.KIND_WARMUP, step="asap typed", node=dialogue.last_node)
        return booking_slot(dialogue.id, value, said=text, answer=asap_answer(lead.flow if lead.flow_id else None))
    if kind == TYPED_SLOT:
        _event(lead, WaqEvent.KIND_WARMUP, step="slot typed", node=dialogue.last_node)
        return booking_slot(dialogue.id, value, said=text)
    if slot_wanted:
        _event(lead, WaqEvent.KIND_WARMUP, step="typed after the call node: not a day or time")
    return free_text(dialogue.id, text)


def asap_answer(flow):
    """booked_asap if the flow's script has it, else None (booked_slot by
    the slot): a script rolled back to one without it still answers an
    "As soon as possible" tap or a typed "now"."""
    script = flow.warmup_script if flow is not None and isinstance(flow.warmup_script, dict) else {}
    return scenario.BOOKED_ASAP if scenario.BOOKED_ASAP in scenario.nodes(script) else None


def tap(dialogue_id, button_id, title=""):
    """A button, tapped or its title typed: a node button (go), a card's plan
    or a card's call."""
    if button_id.startswith(scenario.PDF_PREFIX):
        return plan(dialogue_id, button_id[len(scenario.PDF_PREFIX):])
    if button_id.startswith(scenario.BOOK_PREFIX):
        return book_card(dialogue_id, button_id[len(scenario.BOOK_PREFIX):])
    return go(dialogue_id, button_id, fallback_title=title)


def go(dialogue_id, button_id, fallback_title=""):
    """A node button: `waq:go:<node>`, `waq:go:@action` or `waq:go:@slot:<n>`."""
    target = button_id[len(scenario.GO_PREFIX):]
    if target.startswith(scenario.ACTION_SLOT + ":") or target == scenario.ACTION_SLOT:
        return booking_slot(dialogue_id, _slot_title(dialogue_id, button_id, fallback_title))
    if target == scenario.ACTION_ASAP:
        dialogue = WaqDialogue.objects.select_related("flow").get(pk=dialogue_id)
        return booking_slot(
            dialogue_id, _slot_title(dialogue_id, button_id, fallback_title), answer=asap_answer(dialogue.flow)
        )
    if target.startswith("@"):
        return action(dialogue_id, target)
    dialogue = WaqDialogue.objects.select_related("flow").get(pk=dialogue_id)
    lead = _lead(dialogue)
    entry = entry_of(lead)
    script = dialogue.flow.warmup_script if dialogue.flow and isinstance(dialogue.flow.warmup_script, dict) else {}
    if entry and target in scenario.nodes(script) and target not in scenario.reachable_nodes(script, entry):
        # An old button (e.g. the v2 bridge's comparison of the resorts) to a
        # node no message offers this entry any more: not sent.
        return _hidden_for_entry(dialogue_id, lead, target)
    return send_node(dialogue_id, target).status


def _hidden_for_entry(dialogue_id, lead, what):
    """A resort's lead reached the other resort (an old button): holding,
    and a person is told."""
    _event(lead, WaqEvent.KIND_WARMUP, step="hidden for the entry", target=what, entry=entry_of(lead))
    notify.notify(lead, notify.KIND_WARMUP, f"{NOTICE_OTHER_COAST_HIDDEN} · {(lead.project or '').strip() or '—'}")
    return send_node(dialogue_id, "holding").status


def _slot_title(dialogue_id, button_id, fallback_title):
    """The title of a tapped @slot / @asap button: the title it was last sent
    with (last_buttons: what the customer saw - a dialogue started on an
    older script keeps its old titles), else from its node (by the id's set
    and index; @asap by its action), else the tapped title as received."""
    dialogue = WaqDialogue.objects.get(pk=dialogue_id)
    flow = dialogue.flow
    all_nodes = scenario.entry_nodes(flow.warmup_script if flow else {}, entry_of(_lead(dialogue)))
    tag, index = scenario.slot_index(button_id)
    for button in dialogue.last_buttons or []:
        if button.get("id") != button_id:
            continue
        title = str(button.get("title") or "").strip()
        if title:
            return title[:scenario.BUTTON_TITLE_MAX]
        node = all_nodes.get(button.get("node"))
        if node is None:
            continue
        if button_id == scenario.go_button_id(scenario.ACTION_ASAP, 0):
            found = [b for b in scenario.all_buttons(node) if b.get("go") == scenario.ACTION_ASAP]
            if found:
                return found[0]["title"]
            continue
        if index is None or (not tag and scenario.DAY_BUTTONS in node):
            continue  # a plain index of an older script: the node's sets differ now
        day = node.get(scenario.DAY_BUTTONS) if isinstance(node.get(scenario.DAY_BUTTONS), dict) else {}
        buttons = (day.get("buttons") if tag == scenario.DAY_TAG else node.get("buttons")) or []
        if index < len(buttons) and buttons[index].get("go") == scenario.ACTION_SLOT:
            return buttons[index]["title"]
    return (fallback_title or "").strip()[:scenario.BUTTON_TITLE_MAX]


def action(dialogue_id, name):
    if name == scenario.ACTION_CALL:
        return request_call(dialogue_id)
    if name == scenario.ACTION_ASAP:
        return go(dialogue_id, scenario.go_button_id(scenario.ACTION_ASAP, 0))
    if name == scenario.ACTION_STOP:
        return stop(dialogue_id)
    if name == scenario.ACTION_OTHER_COAST:
        return other_coast(dialogue_id)
    if name == scenario.ACTION_HUMAN:
        return human(dialogue_id)
    if name == scenario.ACTION_SLOT:
        return booking_slot(dialogue_id, "")
    logger.error("waq: unknown warmup action %s", name)
    return "unknown action"


def stop(dialogue_id):
    """No more messages: the stop list (as a STOP reply), the dialogue stops,
    one last answer (stop_done, or the flow's reply_stop)."""
    from .tasks import _opt_out

    now = timezone.now()
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().filter(pk=dialogue_id).first()
        if dialogue is None or dialogue.state not in WaqDialogue.ANSWERING_STATES:
            return "silent"
        dialogue.state = WaqDialogue.STATE_STOPPED
        dialogue.stopped_at = now
        dialogue.save(update_fields=["state", "stopped_at"])
        lead = _lead(dialogue)
        _opt_out(lead.phone, "stop", now)
        from .tasks import _negative_event_data

        WaqEvent.objects.create(lead=lead, kind=WaqEvent.KIND_STOP, data=_negative_event_data(lead, now))
    status = send_node(
        dialogue_id, "stop_done", states=(WaqDialogue.STATE_STOPPED,), ignore_optout=True
    ).status
    _comment(lead, COMMENT_STOP)
    _open_line_note(lead, "stopped")
    return f"stopped ({status})"


def human(dialogue_id):
    """The customer asked for a person: human_done, then the bot is out."""
    outcome = send_node(dialogue_id, "human_done")
    dialogue = _set_state(dialogue_id, WaqDialogue.STATE_HUMAN, human_at=timezone.now())
    if dialogue is None:
        return "silent"
    lead = _lead(dialogue)
    question = _last_question(lead)
    text = f"{NOTICE_HUMAN} · {(lead.project or '').strip() or '—'}"
    notify.notify(lead, notify.KIND_HUMAN, f"{text}\n{question[:notify.QUESTION_MAX]}" if question else text)
    _open_line_note(lead, "human")
    return f"human ({outcome.status})"


def other_coast(dialogue_id):
    dialogue = WaqDialogue.objects.get(pk=dialogue_id)
    lead = _lead(dialogue)
    flow = lead.flow
    script = flow.warmup_script if flow and isinstance(flow.warmup_script, dict) else {}
    stock = flow.warmup_homes if flow else {}
    if not other_coast_shown(lead.payload):
        # Only from an old button (no node offers it to this lead any more).
        return _hidden_for_entry(dialogue_id, lead, scenario.ACTION_OTHER_COAST)
    community = homes.other_community(stock, lead.payload, dialogue.communities_shown, dialogue.homes_shown)
    good = []
    if community and not homes.stock_problem(stock, flow.warmup_prices_max_age_days, timezone.localdate()):
        ctx = Context(dialogue, lead, flow, script, None)
        good = _cards_for(ctx, homes.pick_other(stock, community, scenario.max_cards(script)))
    if not good:
        notify.notify(lead, notify.KIND_WARMUP, f"{NOTICE_NO_OTHER_COAST} · {(lead.project or '').strip() or '—'}")
        return send_node(dialogue_id, "holding").status
    name = (scenario.carousel(script).get("resort_names") or {}).get(community) or community
    outcome = _send_cards(dialogue_id, good, "other_coast_caption", {"other_resort": name})
    if outcome.sent:
        shown = list(dialogue.homes_shown or []) + [card.card_id for card in outcome.message.cards]
        communities = sorted(set(dialogue.communities_shown or []) | {community})
        WaqDialogue.objects.filter(pk=dialogue_id).update(homes_shown=shown, communities_shown=communities)
    return outcome.status


def _card(dialogue_id, card_id):
    dialogue = WaqDialogue.objects.select_related("flow").get(pk=dialogue_id)
    stock = dialogue.flow.warmup_homes if dialogue.flow else {}
    return homes.find_card(stock, card_id)


def plan(dialogue_id, card_id):
    """PDF & floor plan: the document, or the plan image (as JPEG), captioned
    with the card text; then the `plan` node (`plan_missing` if there is
    nothing to send and that node exists)."""
    card = _card(dialogue_id, card_id)
    pdf = (card.home.get("pdf") or "").strip() if card else ""
    image = (card.home.get("plan_image") or "").strip() if card else ""
    media_id = "" if pdf or not image else _jpeg_media_id(image)
    attachment = None
    if card and (pdf or media_id):

        def build(ctx):
            caption, problem = homes.card_body(card, scenario.carousel(ctx.script))
            caption = "" if problem else caption
            if pdf:
                body = {"link": pdf, "filename": f"{card.title}.pdf"}
                kind = "document"
            else:
                body = {"id": media_id}
                kind = "image"
            if caption:
                body["caption"] = caption
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": _to(ctx),
                "type": kind,
                kind: body,
            }
            label = "PDF" if pdf else "Планировка"
            return Message(payload, f"{label}: {card.title}" + (f"\n{caption}" if caption else ""), kind)

        attachment = dialogue_send(dialogue_id, build)
        if not attachment.sent and attachment.status != FAILED:
            return attachment.status
    dialogue = WaqDialogue.objects.select_related("flow").get(pk=dialogue_id)
    all_nodes = scenario.nodes(dialogue.flow.warmup_script if dialogue.flow else {})
    node_id = "plan" if attachment is not None and attachment.sent else "plan_missing"
    if node_id not in all_nodes:
        node_id = "plan"
    values = {}
    if card is not None:
        try:
            values = homes.plan_fields(card, scenario.carousel(dialogue.flow.warmup_script))
        except scenario.Misconfigured:
            values = {}
    return dialogue_send(dialogue_id, lambda ctx: node_message(ctx, node_id, values, tidy=True)).status


def request_call(dialogue_id):
    """A call button (@call, the model's "call", an @slot without a title):
    the `call` node (form or its fallback) asks when suits, then the deal
    goes to the manager (hand_over) - after the answer, so slow Bitrix or
    Telegram calls never delay it, and whatever happened to the send."""
    try:
        status = send_node(dialogue_id, "call").status
    finally:
        hand_over(dialogue_id)
    return status


def book_card(dialogue_id, card_id):
    """Book a call on a card: the card is kept for the booking, the
    `card_call` node (form or its fallback) with {home_label}, then the deal
    goes to the manager (hand_over, as in request_call)."""
    card = _card(dialogue_id, card_id)
    if card is None:
        return request_call(dialogue_id)
    WaqDialogue.objects.filter(pk=dialogue_id).update(book_card_id=card.card_id[:128])

    def build(ctx):
        return node_message(ctx, "card_call", _card_values(ctx, card))

    try:
        status = dialogue_send(dialogue_id, build).status
    finally:
        hand_over(dialogue_id)
    return status


# --------------------------------------------------------------------- booking


def format_form_value(value):
    """A form value as the customer chose it; a YYYY-MM-DD date as "Thu 11 Dec"."""
    text = str(value).strip() if value is not None else ""
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return text
    return f"{day:%a} {day.day} {day:%b}"


def form_values(script, form):
    """{day, time, format} from the form by the script's form_fields mapping
    (identity if not set); absent fields stay absent (the node then refuses)."""
    mapping = {"day": "day", "time": "time", "format": "format"}
    custom = script.get("form_fields") if isinstance(script.get("form_fields"), dict) else {}
    mapping.update({k: v for k, v in custom.items() if not scenario.is_comment(k)})
    values = {}
    for placeholder, key in mapping.items():
        if key in form and form[key] not in (None, ""):
            values[placeholder] = format_form_value(form[key])
    return values


def form_summary(script, form, phone, payload=None):
    """For people (comment, notification): the chosen values, the zone name."""
    values = form_values(script, form)
    parts = [values[key] for key in ("day", "time", "format") if key in values]
    used = set()
    custom = script.get("form_fields") if isinstance(script.get("form_fields"), dict) else {}
    for placeholder in ("day", "time", "format"):
        used.add(custom.get(placeholder, placeholder))
    for key, value in form.items():
        if key in used or key == "flow_token" or value in (None, "", [], {}):
            continue
        parts.append(format_form_value(value) if not isinstance(value, (list, dict)) else json.dumps(value))
    zone = zone_name(phone, payload)
    return f"{', '.join(parts)} ({zone})" if parts else f"({zone})"


def booking_form(dialogue_id, form):
    form = form if isinstance(form, dict) else {}
    dialogue = WaqDialogue.objects.select_related("flow", "lead").get(pk=dialogue_id)
    script = dialogue.flow.warmup_script if dialogue.flow and isinstance(dialogue.flow.warmup_script, dict) else {}
    token_ok = form.get("flow_token") == f"waq:{dialogue_id}"
    values = form_values(script, form)
    summary = form_summary(script, form, dialogue.phone, _lead_payload(dialogue))
    return _book(dialogue_id, {"form": form}, "booked", {**values, "summary": summary}, summary, token_ok)


def booked_slot_node(script, slot):
    """The answer node to a booking by a slot: booked_slot_long for a long or
    cut {slot} (the customer's words are not repeated; wins), booked_slot_own_tz
    for a {slot} naming its own time zone (no "({tz})" after it), else
    booked_slot. An optional node the script lacks is skipped."""
    all_nodes = scenario.nodes(script)
    slot = slot or ""
    if (len(slot) > SLOT_SHORT_MAX or slot.endswith("…")) and scenario.BOOKED_SLOT_LONG in all_nodes:
        return scenario.BOOKED_SLOT_LONG
    if TZ_NAMED.search(slot) and scenario.BOOKED_SLOT_OWN_TZ in all_nodes:
        return scenario.BOOKED_SLOT_OWN_TZ
    return "booked_slot"


def booking_slot(dialogue_id, slot, said="", answer=None):
    """A call request by a slot: a tapped @slot / @asap title, the model's
    time, or the customer's typed day and time (`said`: their words, kept for
    people when {slot} had to be cleaned or cut). `answer`: the answer node
    (booked_asap), else booked_slot_node by the slot."""
    slot = (slot or "").strip()
    if not slot:
        return request_call(dialogue_id)
    dialogue = WaqDialogue.objects.select_related("lead").get(pk=dialogue_id)
    zone = zone_name(dialogue.phone, _lead_payload(dialogue))
    summary = f"{slot} ({zone})"
    booking = {"slot": slot}
    people = summary
    said = (said or "").strip()
    if said:
        booking["text"] = said[:SLOT_SAID_MAX]
        one_line = re.sub(r"\s+", " ", said)
        if one_line != slot:
            people = f"{summary} · {SAID_LABEL}: «{one_line[:SLOT_SAID_MAX]}»"
    node_id = answer or (lambda script: booked_slot_node(script, slot))
    return _book(dialogue_id, booking, node_id, {"slot": slot, "summary": summary}, people, True)


def local_now(phone, payload=None, moment=None):
    """"21:05 (Asia/Muscat)": the customer's local time now, for people."""
    zone = localtime.client_timezone(phone, payload)
    return f"{(moment or clock()).astimezone(zone):%H:%M} ({getattr(zone, 'key', zone)})"


def call_text(first, summary, local, title=""):
    """The deal comment and the notification of a call request, for people:
    the first one of the dialogue says the customer asked for a call and the
    time (or that they named none); after the hand-over, the time chosen;
    always the customer's local time now and the home (if any)."""
    parts = [COMMENT_BOOKED]
    if first:
        parts.append(CALL_REQUESTED)
        parts.append(f"{CALL_TIME}: {summary}" if summary else CALL_NO_TIME)
    else:
        parts.append(f"{CALL_TIME_CHOSEN}: {summary}" if summary else CALL_NO_TIME)
    parts.append(f"{CALL_LOCAL_NOW} {local}")
    if title:
        parts.append(f"дом: {title}")
    return " · ".join(parts)


def _booked_card(dialogue):
    if dialogue.book_card_id and dialogue.flow is not None:
        return homes.find_card(dialogue.flow.warmup_homes, dialogue.book_card_id)
    return None


def hand_over(dialogue_id):
    """A call button: the deal goes to the manager now, once per dialogue -
    stage and responsible (warmup_booked_*), a comment and a notification
    ("клиент попросил звонок", no time yet, the customer's local time), the
    open line note call_requested (if the script has one).
    Marked under the row lock (booking.requested_at) before any effect: a
    second tap, or the time chosen later, never repeats them. Nothing while
    the dialogue does not answer or the flow may not send (manual stop,
    warmup off, not a test number). Returns "handed over", "already" or ''."""
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().filter(pk=dialogue_id).first()
        if dialogue is None or dialogue.state not in WaqDialogue.ANSWERING_STATES:
            return ""
        lead = _lead(dialogue)
        flow = lead.flow if dialogue.flow_id else None
        if flow is None or not applies(lead):
            return ""
        booking = dialogue.booking if isinstance(dialogue.booking, dict) else {}
        if booking.get("requested_at"):
            _event(lead, WaqEvent.KIND_WARMUP, step="call requested again")
            return "already"
        dialogue.booking = {**booking, "requested_at": timezone.now().isoformat()}
        dialogue.save(update_fields=["booking"])
        card = _booked_card(dialogue)
    _event(lead, WaqEvent.KIND_WARMUP, step="call requested")
    deal_failed = _update_booked_deal(lead)
    text = call_text(True, "", local_now(lead.phone, lead.payload), card.title if card else "")
    _comment(lead, text)
    notify.notify(lead, notify.KIND_BOOKED, text)
    _open_line_note(lead, "call_requested")  # the script's note; none = nothing
    if deal_failed:
        alerts.send_alert(f"warmup call request, but the deal was not updated (deal {lead.deal_id})")
        notify.notify(lead, notify.KIND_DEAL_NOT_UPDATED, f"{COMMENT_BOOKED} · {BOOKED_NOT_UPDATED}")
    return "handed over"


def _book(dialogue_id, booking, node_id, values, summary, token_ok):
    """A call request with its time: booked, the answer node (an id, or a
    function of the script giving it), a comment, people. The deal's stage
    and responsible change here only if no call button handed it over
    before (a dialogue started on an older script, the form, the model)."""
    now = timezone.now()
    with transaction.atomic():
        dialogue = WaqDialogue.objects.select_for_update().filter(pk=dialogue_id).first()
        if dialogue is None or dialogue.state not in WaqDialogue.ANSWERING_STATES:
            return "silent"
        card = _booked_card(dialogue)
        title = card.title if card else ""
        before = dialogue.booking if isinstance(dialogue.booking, dict) else {}
        requested_at = before.get("requested_at")
        dialogue.state = WaqDialogue.STATE_BOOKED
        dialogue.booked_at = now
        dialogue.booking = {**booking, "home": title}
        if requested_at:
            dialogue.booking["requested_at"] = requested_at
        dialogue.save(update_fields=["state", "booked_at", "booking"])
        lead = _lead(dialogue)
        if not token_ok:
            _event(lead, WaqEvent.KIND_WARMUP, step="form token mismatch")

    def build(ctx):
        extra = dict(values)
        if card is not None:
            extra.update(_card_values(ctx, card))
        return node_message(ctx, node_id(ctx.script) if callable(node_id) else node_id, extra)

    outcome = dialogue_send(dialogue_id, build, states=(WaqDialogue.STATE_BOOKED,))
    deal_failed = False if requested_at else _update_booked_deal(lead)
    text = call_text(not requested_at, summary, local_now(lead.phone, lead.payload), title)
    _comment(lead, text)
    notify.notify(lead, notify.KIND_BOOKED, text)
    if deal_failed:
        alerts.send_alert(f"warmup booking, but the deal was not updated (deal {lead.deal_id})")
        notify.notify(lead, notify.KIND_DEAL_NOT_UPDATED, f"{COMMENT_BOOKED} · {BOOKED_NOT_UPDATED}")
    _open_line_note(lead, "booked")
    return f"booked ({outcome.status})"


def _update_booked_deal(lead):
    """Stage / responsible after a booking (flow settings; empty = unchanged),
    one crm.deal.update; the contact gets the responsible first, as at the
    qualification. True if the deal update failed."""
    tasks = _tasks()
    flow = lead.flow
    fields = {}
    if (flow.warmup_booked_stage_id or "").strip():
        fields["STAGE_ID"] = flow.warmup_booked_stage_id.strip()
    if flow.warmup_booked_responsible_id:
        fields["ASSIGNED_BY_ID"] = flow.warmup_booked_responsible_id
    if not fields:
        return False
    cfg = _settings()
    try:
        from separator.bitrix.crest import call_method

        appinstance = tasks._app_instance(cfg)
        if appinstance is None:
            raise Exception("no Bitrix app instance for the sender line")
        if flow.warmup_booked_responsible_id:
            tasks._reassign_contact(call_method, appinstance, lead, flow.warmup_booked_responsible_id)
        answer = call_method(appinstance, "crm.deal.update", {"id": lead.deal_id, "fields": fields})
        if isinstance(answer, dict) and answer.get("result"):
            return False
        _event(lead, WaqEvent.KIND_BITRIX_ERROR, error="warmup booking crm.deal.update: unexpected answer")
    except Exception as exc:
        _event(lead, WaqEvent.KIND_BITRIX_ERROR, error=f"warmup booking crm.deal.update: {alerts.error_brief(exc)}")
    return True


# ------------------------------------------------------------------- free text


def _button_titles(script):
    """[Choose call time] [Not ready yet] under a model answer: the titles of
    the script's buttons going to @call and to `notready` (never from code)."""
    found = {}
    for node_id, node in scenario.nodes(script).items():
        for index, button in enumerate(node.get("buttons") or []):
            go_to = button.get("go")
            if go_to in (scenario.ACTION_CALL, "notready") and go_to not in found:
                found[go_to] = {"id": scenario.go_button_id(go_to, index), "title": button["title"], "node": node_id}
    return [found[key] for key in (scenario.ACTION_CALL, "notready") if key in found]


def _holding(dialogue_id, lead, question, once):
    """`holding` (once per dialogue if `once`) and the question to a person."""
    status = "holding skipped"
    if once:

        def claim(dialogue):
            if dialogue.holding_sent_at is not None:
                return "holding already sent"
            dialogue.holding_sent_at = timezone.now()
            dialogue.save(update_fields=["holding_sent_at"])
            return ""

        status = send_node(dialogue_id, "holding", claim=claim).status
    else:
        status = send_node(dialogue_id, "holding").status
    notify.notify(lead, notify.KIND_QUESTION, notify.question_text(lead, question))
    return f"holding ({status})"


def free_text(dialogue_id, question):
    """A typed message: the model's answer from the flow's facts, or holding."""
    dialogue = WaqDialogue.objects.get(pk=dialogue_id)
    lead = _lead(dialogue)
    flow = lead.flow
    if flow is None:
        return "no flow"
    if not flow.warmup_llm_enabled:
        if BOT_QUESTION.search(question or ""):
            return send_node(dialogue_id, "bot").status
        return _holding(dialogue_id, lead, question, once=True)

    from . import agent

    history = agent.history(lead, HISTORY_MESSAGES)
    try:
        result = agent.reply(flow.warmup_facts, history, question, lead)
    except agent.AgentUnavailable as exc:
        _event(lead, WaqEvent.KIND_LLM_ERROR, error_kind=exc.kind, error=str(exc)[:1000], step="warmup")
        alerts.send_alert(f"warmup LLM unavailable [{exc.kind}] (deal {lead.deal_id}): holding sent")
        if BOT_QUESTION.search(question or ""):
            return send_node(dialogue_id, "bot").status
        return _holding(dialogue_id, lead, question, once=False)

    kind = result["action"]
    if kind == agent.ACTION_ANSWER:
        problem = agent.check_answer(result.get("text") or "", flow)
        if problem:
            _event(lead, WaqEvent.KIND_LLM_ERROR, error_kind="answer_refused", error=problem, step="warmup")
            return _holding(dialogue_id, lead, question, once=False)
        return _send_answer(dialogue_id, result["text"].strip())
    if kind == agent.ACTION_BOT:
        return send_node(dialogue_id, "bot").status
    if kind == agent.ACTION_CALL:
        return action(dialogue_id, scenario.ACTION_CALL)
    if kind == agent.ACTION_STOP:
        return action(dialogue_id, scenario.ACTION_STOP)
    if kind == agent.ACTION_HUMAN:
        return action(dialogue_id, scenario.ACTION_HUMAN)
    if kind == agent.ACTION_BOOK:
        when = (result.get("when") or "").strip()
        problem = agent.check_when(when, flow)
        if problem:
            _event(lead, WaqEvent.KIND_LLM_ERROR, error_kind="when_refused", error=problem, step="warmup")
            return _holding(dialogue_id, lead, question, once=False)
        return booking_slot(dialogue_id, when)
    # unsure / anything else: a person answers.
    _event(lead, WaqEvent.KIND_LLM_ERROR, error_kind="unsure", error=str(result.get("reason") or "")[:500], step="warmup")
    return _holding(dialogue_id, lead, question, once=False)


def _send_answer(dialogue_id, text):
    """The model's answer (+ the disclosure paragraph on the first one), with
    the script's call / not-ready buttons."""
    state = {}

    def build(ctx):
        body = text
        first = ctx.dialogue.disclosed_at is None and ctx.dialogue.llm_answers == 0
        disclosure = (ctx.flow.warmup_disclosure or "").strip()
        if disclosure and first:
            body = f"{text}\n\n{disclosure}"
            state["disclosed"] = True
        if len(body) > scenario.BODY_MAX:
            raise scenario.Misconfigured(f"answer {len(body)} chars, max {scenario.BODY_MAX}")
        buttons = _button_titles(ctx.script)
        if buttons:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": _to(ctx),
                "type": "interactive",
                "interactive": _interactive_buttons(body, buttons),
            }
            return Message(payload, _readable(body, buttons), "interactive", buttons)
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": _to(ctx),
            "type": "text",
            "text": {"body": body},
        }
        return Message(payload, body, "text")

    outcome = dialogue_send(dialogue_id, build)
    if outcome.sent:
        fields = {"llm_answers": F("llm_answers") + 1}
        if state.get("disclosed"):
            fields["disclosed_at"] = timezone.now()
        WaqDialogue.objects.filter(pk=dialogue_id).update(**fields)
    return f"answered ({outcome.status})"


# ------------------------------------------------------------------- schedule


def nudge(dialogue_id):
    """The one nudge to a silent dialogue: claimed before the request."""

    def claim(dialogue):
        if dialogue.nudge_sent_at is not None:
            return "nudge already sent"
        if dialogue.inbound_count or dialogue.state != WaqDialogue.STATE_ACTIVE:
            return "customer answered"
        # Again right before the request, at this very moment: run_schedule
        # decided with the run's start time (reminders and earlier nudges
        # may have taken a while) - never after the moment, never at night.
        now = timezone.now()
        flow = dialogue.flow
        if flow is None:
            return "no flow"
        zone = localtime.client_timezone(dialogue.phone, _lead_payload(dialogue))
        status, _target = nudge_status(now, dialogue.last_inbound_at, zone, flow)
        if status != NUDGE_DUE:
            return f"nudge {status}"
        dialogue.nudge_sent_at = now
        dialogue.save(update_fields=["nudge_sent_at"])
        return ""

    return send_node(dialogue_id, "nudge", claim=claim).status


def nudge_moment(last_inbound_at, zone, flow):
    """The nudge's moment for a customer silent since last_inbound_at
    (localtime.nudge_target with the flow's settings), or None."""
    return localtime.nudge_target(
        last_inbound_at,
        zone,
        flow.warmup_nudge_after_min,
        flow.warmup_nudge_before_min,
        flow.warmup_nudge_day_from_hour,
        flow.warmup_nudge_day_to_hour,
        min_stretch=NUDGE_LEAD,
    )


def nudge_status(now, last_inbound_at, zone, flow):
    """(NUDGE_WAIT | NUDGE_DUE | NUDGE_MISSED, target). Due: target - NUDGE_LEAD
    <= now <= target, now not before earliest and daytime for the customer.
    After the target (or with no daytime moment at all) it is missed: never
    sent later, so never at night and never after latest."""
    target = nudge_moment(last_inbound_at, zone, flow)
    if target is None or now > target:
        return NUDGE_MISSED, target
    if now < target - NUDGE_LEAD:
        return NUDGE_WAIT, target
    earliest = last_inbound_at + timedelta(minutes=flow.warmup_nudge_after_min)
    if now < earliest or not localtime.is_daytime(
        now, zone, flow.warmup_nudge_day_from_hour, flow.warmup_nudge_day_to_hour
    ):
        return NUDGE_WAIT, target
    return NUDGE_DUE, target


def _nudge_missed(dialogue, zone, target, now):
    """One warmup event per dialogue: the nudge will not go (no new column:
    the event itself is the mark)."""
    lead = dialogue.lead
    try:
        if WaqEvent.objects.filter(lead=lead, kind=WaqEvent.KIND_WARMUP, data__step=NUDGE_MISSED_STEP).exists():
            return
    except Exception as exc:  # the journal never stops the other nudges
        logger.error("waq: nudge_missed check failed: %s", alerts.error_brief(exc))
        return
    reason = "no daytime moment in the window" if target is None else "schedule did not run before the moment"
    _event(
        lead,
        WaqEvent.KIND_WARMUP,
        step=NUDGE_MISSED_STEP,
        reason=reason,
        zone=getattr(zone, "key", str(zone)),
        target=target.isoformat() if target else None,
        target_local=target.astimezone(zone).strftime("%Y-%m-%d %H:%M") if target else None,
        checked_at=now.isoformat(),
    )


def run_schedule(now=None):
    """From tasks.run_schedule (every 5 minutes): nudges, then closing.
    Never raises (the rest of the schedule must run)."""
    result = {"nudged": 0, "closed": 0}
    now = now or timezone.now()
    try:
        candidates = (
            WaqDialogue.objects.filter(
                state=WaqDialogue.STATE_ACTIVE,
                inbound_count=0,
                nudge_sent_at__isnull=True,
                last_inbound_at__gte=now - WINDOW,
                flow__warmup_enabled=True,
                flow__enabled=True,
            )
            .select_related("flow", "lead")
            .order_by("last_inbound_at")
        )
        for dialogue in candidates:
            if result["nudged"] >= NUDGE_MAX_PER_RUN:
                break
            # Only a sent nudge counts towards the limit: those not due yet
            # (or missed) never use it up.
            zone = localtime.client_timezone(dialogue.phone, _lead_payload(dialogue))
            status, target = nudge_status(now, dialogue.last_inbound_at, zone, dialogue.flow)
            if status == NUDGE_MISSED:
                _nudge_missed(dialogue, zone, target, now)
                continue
            if status != NUDGE_DUE:
                continue
            if nudge(dialogue.id) == SENT:
                result["nudged"] += 1
    except Exception as exc:
        logger.error("waq: warmup nudges failed: %s", alerts.error_brief(exc))
    try:
        for dialogue in WaqDialogue.objects.filter(
            state__in=WaqDialogue.ANSWERING_STATES, flow__isnull=False
        ).select_related("flow"):
            if now - dialogue.started_at < timedelta(days=dialogue.flow.warmup_dialogue_days):
                continue
            if _set_state(dialogue.id, WaqDialogue.STATE_CLOSED, closed_at=now) is not None:
                result["closed"] += 1
    except Exception as exc:
        logger.error("waq: warmup closing failed: %s", alerts.error_brief(exc))
    return result


# -------------------------------------------------------------------- operator


def operator_takeover(dialogue_ids, state=WaqDialogue.STATE_OPERATOR, user="", now=None):
    """Worker side of the operator hook (rows that were locked by a send):
    operator (a person wrote) or stopped (#wa_block)."""
    from . import trace

    now = now or timezone.now()
    stamp = {"operator_at": now} if state == WaqDialogue.STATE_OPERATOR else {"stopped_at": now}
    done = 0
    for dialogue_id in dialogue_ids or []:
        dialogue = _set_state(dialogue_id, state, **stamp)
        if dialogue is not None:
            done += 1
            lead = _lead(dialogue)
            _event(lead, WaqEvent.KIND_OPERATOR, step="worker", bitrix_user_id=user, state=state)
            if state == WaqDialogue.STATE_OPERATOR:
                trace.emit_for(lead.id, lead.flow, trace.operator_line(user))
    return done

