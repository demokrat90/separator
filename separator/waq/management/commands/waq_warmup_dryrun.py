"""What the warmup dialogue would send for given quiz answers - nothing is sent.

    manage.py waq_warmup_dryrun --campaign 24553754792 --payload leads.json \
        [--script warmup-script.json] [--homes homes.json] [--today YYYY-MM-DD] \
        [--local-time HH:MM] --out DIR

No database writes and no HTTP (Graph, Bitrix, Telegram, Anthropic): the flow
is read (if it exists) and overridden by the files given. For each lead of the
file ({"leads": [{"deal_id", "payload": {..., "phone_cc"}}]}) DIR gets
<deal_id>.json with the payloads that would go to Graph: the carousel (each
card: id, text, length, line breaks, image, buttons), the bridge, every node
of the script with its buttons, the other coast, the plan of the first card,
the call form, the booked answer on a sample form, the nudge, and what
happens to sample typed answers right after "Choose call time" and "Book a
call" on the first card (a day and time books the call while the model is off),
and the call step: the hand-over at the tap (stage, responsible, the comment
and notification for people), the call node with its time buttons for the
customer's local time (--local-time HH:MM on --today, in each lead's zone;
default now), and each button's answer with the second notification.
Nodes are as the lead's entry gets them (its quiz page: community_slug, ''
= home page; by_entry), each marked reachable or not for that entry; the
other coast is not built for a lead from a resort's page.
Problems are listed at the end of each file and in DIR/summary.md.
"""

import json
from datetime import date, datetime, time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from separator.waq import homes, scenario, warmup
from separator.waq.models import WaqDialogue, WaqFlow, WaqLead

SAMPLE_FORM = {"day": "2026-12-11", "time": "10:30", "format": "Zoom"}
# Typed answers to "reply here with a day and time" (made up, no customer's).
SAMPLE_TYPED = (
    "Thursday 3pm",
    "tomorrow after 5 pm UK time",
    "Thursday 3pm Dubai time",
    "*Monday* 10:30\nor Tuesday morning",
    "Any time on Friday works for me, but I'd prefer the afternoon because of work - "
    "and please call on WhatsApp, not Zoom",
    "15 Dec",
    "Tomorrow morning",
    "now",
    " ASAP! ",
    "As soon as possible.",
    "Right now",
    "now is not good, tomorrow 3pm",
    "What is the payment plan?",
    "Is it ready by March?",
    "Not now",
    "STOP",
    "are you a bot?",
)


def _load_json(path, option):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CommandError(f"{option}: {exc}")


def example_phone(country_code):
    """A valid example mobile number (phonenumbers' own) for the country code, for
    the time zone only; never a real customer number."""
    try:
        import phonenumbers

        region = phonenumbers.region_code_for_country_code(int(str(country_code).lstrip("+")))
        # A mobile: leads come from mobiles, and their zones differ from landlines'.
        number = phonenumbers.example_number_for_type(region, phonenumbers.PhoneNumberType.MOBILE)
        number = number or phonenumbers.example_number(region)
        if number is not None:
            return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    except Exception:
        pass
    return "+971500000000"


def _message_dump(message):
    return {"readable": message.readable, "payload": message.payload}


def _buttons_dump(buttons):
    return [{"title": b.get("title"), "length": len(b.get("title") or ""), "go": b.get("go")} for b in buttons or []]


def _node_dump(script, node_id, entry=""):
    node = scenario.entry_nodes(script, entry).get(node_id) or {}
    day = node.get(scenario.DAY_BUTTONS) if isinstance(node.get(scenario.DAY_BUTTONS), dict) else None
    return {
        "buttons": _buttons_dump(node.get("buttons")),
        "day_buttons": (
            {"from_hour": day.get("from_hour"), "to_hour": day.get("to_hour"), "buttons": _buttons_dump(day.get("buttons"))}
            if day
            else None
        ),
        "flow_cta": node.get("flow_cta"),
        "fallback": node.get("fallback"),
    }


class Command(BaseCommand):
    help = "Show the warmup messages for quiz answers from a file (no database writes, no HTTP)."

    def add_arguments(self, parser):
        parser.add_argument("--campaign", required=True)
        parser.add_argument("--payload", required=True, help="JSON file: {'leads': [{'deal_id', 'payload'}]}")
        parser.add_argument("--script", default="")
        parser.add_argument("--homes", default="")
        parser.add_argument("--today", default="", help="YYYY-MM-DD for the price age check (default: today)")
        parser.add_argument(
            "--local-time",
            default="",
            help="HH:MM: the customer's local time on --today (each lead's own zone) for what depends on it: "
            "the call node's buttons, 'у клиента сейчас' (default: now)",
        )
        parser.add_argument("--out", required=True, help="output directory")

    def handle(self, *args, **options):
        stored = WaqFlow.objects.filter(campaign_id=options["campaign"]).first()
        flow = WaqFlow(campaign_id=options["campaign"], name="dry run", enabled=True, warmup_enabled=True)
        if stored is not None:
            for field in WaqFlow._meta.concrete_fields:
                if field.name != "id":
                    setattr(flow, field.attname, getattr(stored, field.attname))
        if options["script"]:
            flow.warmup_script = _load_json(options["script"], "--script")
        if options["homes"]:
            flow.warmup_homes = _load_json(options["homes"], "--homes")
        try:
            today = date.fromisoformat(options["today"]) if options["today"] else timezone.localdate()
        except ValueError:
            raise CommandError("--today: expected YYYY-MM-DD")
        try:
            self.local_time = time.fromisoformat(options["local_time"]) if options["local_time"] else None
        except ValueError:
            raise CommandError("--local-time: expected HH:MM")
        leads = (_load_json(options["payload"], "--payload") or {}).get("leads") or []
        if not leads:
            raise CommandError("--payload: no leads")
        out = Path(options["out"])
        out.mkdir(parents=True, exist_ok=True)

        script = flow.warmup_script if isinstance(flow.warmup_script, dict) else {}
        common = [f"script: {e}" for e in scenario.validate(script)]
        common += [f"homes: {e}" for e in homes.validate_stock(flow.warmup_homes)]
        common += [f"script: {e}" for e in homes.stock_placeholder_problems(script, flow.warmup_homes)]
        summary = [
            f"# warmup dry run · campaign {flow.campaign_id} · {today.isoformat()}"
            + (f" · customer's local time {self.local_time:%H:%M}" if self.local_time else " · local time: now"),
            "",
            f"Script problems: {len([e for e in common if e.startswith('script')])}; "
            f"stock problems: {len([e for e in common if e.startswith('homes')])}; "
            f"price_date {(flow.warmup_homes or {}).get('price_date')}, "
            f"max age {flow.warmup_prices_max_age_days} days; "
            f"form: {'id ' + flow.warmup_call_flow_id if flow.warmup_call_flow_id else 'none (fallback texts)'}",
            "",
        ]
        summary += [f"- {e}" for e in common]
        summary.append("")
        for item in leads:
            result = self._one(flow, script, item, today, common)
            name = f"{item.get('deal_id', 'lead')}.json"
            (out / name).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            cards = result.get("carousel", {}).get("cards", [])
            longest = max((c["length"] for c in cards), default=0)
            summary.append(
                f"## {item.get('deal_id')} · {json.dumps(item.get('payload', {}).get('community_slug'))} · "
                f"{item.get('payload', {}).get('property_type')!r}"
            )
            summary.append(
                f"- entry: {result.get('entry') or 'home page'}; nodes not reachable for it: "
                f"{', '.join(sorted(n for n, v in result['nodes'].items() if not v.get('reachable'))) or '—'}"
            )
            summary.append(
                f"- {result['carousel'].get('kind')}: {len(cards)} cards, longest text {longest}/160; "
                f"tz {result.get('tz')} ({result.get('tz_zone')}, by {result.get('tz_source')})"
            )
            summary.append(f"- cards: {', '.join(c['id'] for c in cards) or '—'}")
            summary.append(
                f"- caption: {result['carousel'].get('caption_key') or '—'} "
                f"(all quiz answers matched: {'yes' if result.get('exact_match') else 'no'})"
            )
            plan = result.get("plan_first_card") or {}
            if plan:
                text = ((plan.get("node") or {}).get("readable") or "(not built)").replace("\n", "\n  > ")
                summary.append(f"- first card {plan['card']}: {plan['attachment']}, then {plan.get('node_id')}:\n  > {text}")
            summary.append(f"- other coast: {result.get('other_coast', {}).get('community') or '—'}")
            for label, titles in (result.get("buttons_after") or {}).items():
                shown_titles = " ".join(f"[{t}]" for t in titles) if isinstance(titles, list) else titles
                summary.append(f"- buttons, {label}: {shown_titles or '(none)'}")
            call_step = result.get("call_step") or {}
            if call_step:
                summary.append(f"- call step, customer's local time {call_step['local_time']}:")
                summary.append(f"  - hand-over at the tap: {call_step['hand_over']}")
                for asked in call_step.get("asked") or []:
                    message = (asked.get("message") or {}).get("readable") or "(not built)"
                    summary.append(f"  - «{asked['tap']}» → {asked.get('node')}:\n    > " + message.replace("\n", "\n    > "))
                    summary.append(f"    - people: {asked.get('people')}")
                    for answer in asked.get("answers") or []:
                        if answer.get("node"):
                            text = ((answer.get("message") or {}).get("readable") or "(not built)").replace("\n", " ")
                            summary.append(f"    - [{answer['button']}] → {answer['node']}: {text}")
                            summary.append(f"      - people: {answer['people']}")
                        else:
                            summary.append(f"    - [{answer['button']}] → {answer['then']}")
            for key, label in (("typed_after_call", "Choose call time"), ("typed_after_card_call", "Book a call")):
                typed = result.get(key)
                if not typed or not typed.get("asked_node"):
                    continue
                summary.append(
                    f"- typed after «{label}» ({typed['asked_node']}, model "
                    f"{'on' if typed['llm_enabled'] else 'off'}, day and time read: "
                    f"{'yes' if typed['slot_wanted'] else 'no'}):"
                )
                for entry in typed["answers"]:
                    said = entry["text"].replace("\n", "\\n")
                    if entry["kind"] in ("slot", "asap"):
                        answer = ((entry.get("message") or {}).get("readable") or "(not built)").replace("\n", " ")
                        summary.append(f"  - {said!r} → slot {entry['slot']!r} → {entry['node']}: {answer}")
                    else:
                        summary.append(f"  - {said!r} → {entry['kind']}: {entry['then']}")
            problems = result["problems"][len(common):]
            summary.append(f"- problems: {len(problems)}" + ("".join(f"\n  - {p}" for p in problems)))
            summary.append(f"- file: {name}")
            summary.append("")
        (out / "summary.md").write_text("\n".join(summary), encoding="utf-8")
        self.stdout.write("\n".join(summary))

    def _one(self, flow, script, item, today, common):
        payload = item.get("payload") or {}
        phone = example_phone(payload.get("phone_cc") or "+971")
        lead = WaqLead(deal_id=item.get("deal_id") or 0, phone=phone, payload=payload, flow=flow)
        dialogue = WaqDialogue(lead=lead, phone=phone, deal_id=lead.deal_id, flow=flow, last_inbound_at=timezone.now())
        dialogue.id = "dryrun"
        ctx = warmup.Context(dialogue, lead, flow, script, None)
        if self.local_time is not None:
            zone = warmup.localtime.client_timezone(phone, payload)
            ctx.now = datetime.combine(today, self.local_time, tzinfo=zone)
        problems = list(common)
        result = {"deal_id": item.get("deal_id"), "payload": payload, "example_phone": phone}

        def attempt(label, build):
            try:
                return build()
            except (scenario.Misconfigured, KeyError, TypeError, ValueError) as exc:
                problems.append(f"{label}: {exc}")
                return None

        result["tz"] = attempt("tz", lambda: warmup.tz_label(script, phone, payload))
        zone, source = warmup.localtime.client_timezone_with_source(phone, payload)
        result["tz_zone"] = zone.key
        result["tz_source"] = source
        stock_problem = homes.stock_problem(flow.warmup_homes, flow.warmup_prices_max_age_days, today)
        picked, exact = (
            homes.pick_with_match(
                flow.warmup_homes, payload, scenario.max_cards(script), type_cards=scenario.type_caption(script)
            )
            if not stock_problem
            else ([], True)
        )
        entry = scenario.entry(payload)
        result["entry"] = entry
        result["exact_match"] = exact
        good, card_problems = warmup.usable_cards(ctx, picked)
        problems += [f"card dropped: {p}" for p in card_problems]
        carousel = {"cards": []}
        for card, text in good:
            carousel["cards"].append(
                {
                    "id": card.card_id,
                    "text": text,
                    "length": len(text),
                    "line_breaks": text.count("\n"),
                    "image": card.home.get("card_image"),
                    "buttons": [f"waq:pdf:{card.card_id}", f"waq:book:{card.card_id}"],
                }
            )
        if stock_problem or not good:
            carousel["kind"] = "fallback"
            carousel["reason"] = stock_problem or homes.PROBLEM_NO_HOMES
            carousel["reply_qual"] = flow.reply_qual
        elif len(good) == 1:
            carousel["kind"] = "single"
            carousel["caption_key"] = warmup.caption_key(script, exact)
            message = attempt(
                "single",
                lambda: warmup.single_message(
                    ctx, good[0][0], f"<media id of {good[0][0].home['card_image']} as JPEG>", carousel["caption_key"]
                ),
            )
            carousel["message"] = _message_dump(message) if message else None
        else:
            carousel["kind"] = "carousel"
            carousel["caption_key"] = warmup.caption_key(script, exact)
            caption = scenario.carousel(script).get(carousel["caption_key"]) or ""
            message = attempt("carousel", lambda: warmup.carousel_message(ctx, good, caption))
            carousel["message"] = _message_dump(message) if message else None
        result["carousel"] = carousel

        first = good[0][0] if good else None
        card_values = (
            attempt("card fields", lambda: homes.plan_fields(first, scenario.carousel(script))) if first else {}
        )
        sample_values = {
            **(card_values or {}),
            "other_resort": "",
            "slot": "Tomorrow morning",
            "summary": "",
            **warmup.form_values(script, self._sample_form(script)),
        }
        nodes = {}
        reachable = scenario.reachable_nodes(script, entry)
        for node_id in scenario.nodes(script):
            tidy = node_id in ("plan", "plan_missing")
            message = attempt(
                f"node {node_id}",
                lambda node_id=node_id, tidy=tidy: warmup.node_message(ctx, node_id, sample_values, tidy=tidy),
            )
            nodes[node_id] = {
                **_node_dump(script, node_id, entry),
                "reachable": node_id in reachable,
                "message": _message_dump(message) if message else None,
            }
        result["nodes"] = nodes
        result["bridge"] = nodes.get("bridge")
        result["nudge"] = nodes.get("nudge")
        result["buttons_after"] = self._buttons_after(
            ctx, script, sample_values, sorted({c.community for c, _ in good}), entry, reachable
        )

        community = None
        other = {"community": None, "hidden": "lead from a resort's page"}
        if warmup.other_coast_shown(payload):
            community = homes.other_community(
                flow.warmup_homes, payload, sorted({c.community for c, _ in good}), [c.card_id for c, _ in good]
            )
            other = {"community": community}
        if community:
            other_good, other_problems = warmup.usable_cards(ctx, homes.pick_other(flow.warmup_homes, community))
            problems += [f"other coast card dropped: {p}" for p in other_problems]
            name = (scenario.carousel(script).get("resort_names") or {}).get(community) or community
            if len(other_good) >= 2:
                message = attempt(
                    "other coast",
                    lambda: warmup.carousel_message(
                        ctx, other_good, scenario.render(scenario.carousel(script).get("other_coast_caption") or "", {"other_resort": name})
                    ),
                )
                other["message"] = _message_dump(message) if message else None
            other["cards"] = [c.card_id for c, _ in other_good]
        result["other_coast"] = other

        if first is not None:
            pdf = first.home.get("pdf")
            plan_image = first.home.get("plan_image")
            plan = {"card": first.card_id, "pdf": pdf, "plan_image": plan_image}
            plan["attachment"] = "document" if pdf else ("image (webp -> JPEG upload)" if plan_image else "none")
            node_id = "plan" if (pdf or plan_image) or "plan_missing" not in scenario.nodes(script) else "plan_missing"
            message = attempt(f"plan node {node_id}", lambda: warmup.node_message(ctx, node_id, sample_values, tidy=True))
            plan["node_id"] = node_id
            plan["node"] = _message_dump(message) if message else None
            result["plan_first_card"] = plan
            message = attempt("card_call", lambda: warmup.node_message(ctx, "card_call", sample_values))
            result["card_call_first_card"] = _message_dump(message) if message else None

        result["call"] = nodes.get("call")
        form = self._sample_form(script)
        form_ready = warmup.form_values(script, form)
        message = attempt(
            "booked",
            lambda: warmup.node_message(
                ctx, "booked", {**sample_values, **form_ready, "summary": warmup.form_summary(script, form, phone, payload)}
            ),
        )
        result["booked_on_sample_form"] = {"form": form, "message": _message_dump(message) if message else None}

        asked = attempt("call", lambda: warmup.node_message(ctx, "call", sample_values))
        result["typed_after_call"] = self._typed(ctx, flow, phone, asked, None, attempt)
        if first is not None:
            asked = attempt(
                "card_call", lambda: warmup.node_message(ctx, "card_call", warmup._card_values(ctx, first))
            )
            result["typed_after_card_call"] = self._typed(ctx, flow, phone, asked, first, attempt)
        result["call_step"] = self._call_step(ctx, flow, script, phone, first, attempt)
        result["problems"] = problems
        return result

    @staticmethod
    def _buttons_after(ctx, script, values, shown, entry, reachable):
        """Node buttons as this dialogue would get them: a topic already read
        gives its place to an unread one (none left, for a resort's lead: to
        "Not ready yet"); no "Show other coast" once both resorts were in the
        carousel, or for a resort's lead."""
        result = {}
        topic_ids = [go for go, _title in scenario.topics(script, entry)]
        cases = [("coasts after the carousel", "coasts", [])] if "coasts" in reachable else []
        for node_id in topic_ids:
            read = [t for t in topic_ids if t != node_id]
            cases.append((f"{node_id} after {' and '.join(read[:1])}", node_id, read[:1]))
        cases.append(("plan after every topic", "plan", topic_ids))
        cases.append(("plan_missing after every topic", "plan_missing", topic_ids))
        saved = (ctx.dialogue.seen_nodes, ctx.dialogue.communities_shown)
        try:
            for label, node_id, read in cases:
                if node_id not in scenario.nodes(script):
                    continue
                ctx.dialogue.seen_nodes = list(read)
                ctx.dialogue.communities_shown = list(shown)
                try:
                    message = warmup.node_message(ctx, node_id, values, tidy=node_id in ("plan", "plan_missing"))
                except scenario.Misconfigured as exc:
                    result[label] = f"(not built: {exc})"
                    continue
                result[label] = [b["title"] for b in message.buttons]
        finally:
            ctx.dialogue.seen_nodes, ctx.dialogue.communities_shown = saved
        return result

    @staticmethod
    def _call_step(ctx, flow, script, phone, card, attempt):
        """A call button tapped: the hand-over (once per dialogue), the call
        node as sent at this local time, and each of its buttons' answers."""
        payload = ctx.lead.payload
        moment = ctx.now or warmup.clock()
        local = warmup.local_now(phone, payload, moment)
        zone = warmup.zone_name(phone, payload)
        result = {
            "local_time": local,
            "hand_over": (
                f"stage {(flow.warmup_booked_stage_id or '').strip() or '(unchanged)'}, "
                f"responsible {flow.warmup_booked_responsible_id or '(unchanged)'}, comment + notification"
            ),
            "asked": [],
        }
        taps = [("Choose call time / Book a 10-min call", "call", {}, None)]
        if card is not None:
            taps.append(("Book a call (first card)", "card_call", warmup._card_values(ctx, card), card))
        for label, node_id, values, tapped_card in taps:
            title = tapped_card.title if tapped_card is not None else ""
            asked = attempt(f"{node_id} (call step)", lambda node_id=node_id, values=values: warmup.node_message(ctx, node_id, values))
            entry = {"tap": label, "people": warmup.call_text(True, "", local, title)}
            if asked is None:
                result["asked"].append(entry)
                continue
            entry.update(node=asked.node, message=_message_dump(asked), answers=[])
            for button in asked.buttons:
                button_id, button_title = button["id"], button["title"]
                if button_id == scenario.go_button_id(scenario.ACTION_ASAP, 0):
                    answer_node = scenario.BOOKED_ASAP
                elif scenario.slot_index(button_id)[1] is not None:
                    answer_node = warmup.booked_slot_node(script, button_title)
                else:
                    entry["answers"].append({"button": button_title, "then": f"the tap {button_id}"})
                    continue
                summary = f"{button_title} ({zone})"
                answer_values = {"slot": button_title, "summary": summary, **values}
                message = attempt(
                    f"{answer_node} for [{button_title}]",
                    lambda answer_node=answer_node, answer_values=answer_values: warmup.node_message(
                        ctx, answer_node, answer_values
                    ),
                )
                entry["answers"].append(
                    {
                        "button": button_title,
                        "node": answer_node,
                        "message": _message_dump(message) if message else None,
                        "people": warmup.call_text(False, summary, local, title),
                    }
                )
            result["asked"].append(entry)
        return result

    @staticmethod
    def _typed(ctx, flow, phone, asked, card, attempt):
        """Sample typed answers right after the call node (as sent: the form or
        its fallback): what the bot would do with each."""
        if asked is None:
            return {"asked_node": None}
        slot_wanted = warmup.wants_slot(flow, asked.node)
        result = {
            "asked_node": asked.node,
            "llm_enabled": bool(flow.warmup_llm_enabled),
            "slot_wanted": slot_wanted,
            "answers": [],
        }
        zone = warmup.zone_name(phone, ctx.lead.payload)
        for text in SAMPLE_TYPED:
            kind, value = warmup.read_typed(text, asked.buttons, slot_wanted)
            entry = {"text": text, "kind": kind}
            if kind in (warmup.TYPED_SLOT, warmup.TYPED_ASAP):
                values = {"slot": value, "summary": f"{value} ({zone})"}
                if card is not None:
                    values.update(warmup._card_values(ctx, card))
                node_id = warmup.booked_slot_node(ctx.script, value)
                if kind == warmup.TYPED_ASAP and scenario.BOOKED_ASAP in scenario.nodes(ctx.script):
                    node_id = scenario.BOOKED_ASAP
                message = attempt(f"{node_id} for {text!r}", lambda: warmup.node_message(ctx, node_id, values))
                entry.update(
                    slot=value, slot_length=len(value), node=node_id, then=f"{node_id}; the bot is out; deal: booked stage"
                )
                entry["message"] = _message_dump(message) if message else None
            elif kind == warmup.TYPED_BUTTON:
                entry.update(button=value, then=f"the tap {value}")
            elif kind == warmup.TYPED_STOP:
                entry["then"] = "stop_done; the number goes to the stop list"
            elif flow.warmup_llm_enabled:
                entry["then"] = "the model"
            elif warmup.BOT_QUESTION.search(text):
                entry["then"] = "bot"
            else:
                entry["then"] = "holding (once) + the question to a person"
            result["answers"].append(entry)
        return result

    @staticmethod
    def _sample_form(script):
        mapping = script.get("form_fields") if isinstance(script.get("form_fields"), dict) else {}
        return {mapping.get(key, key): value for key, value in SAMPLE_FORM.items()}
