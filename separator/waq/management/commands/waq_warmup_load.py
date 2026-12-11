"""Load the warmup settings of a flow from files.

    manage.py waq_warmup_load --campaign 24553754792 --script warmup-script.json \
        --homes homes.json [--facts facts.md] [--banned banned.txt] [--apply]

Only the fields given are touched (warmup_script, warmup_homes, warmup_facts,
warmup_banned). Prints what would change; without --apply nothing is saved.
An invalid script or stock is refused (the same checks as the admin).
The facts and the banned words are private: only their sizes are printed.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from separator.waq import homes, scenario
from separator.waq.models import WaqFlow


def _read(path, option):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise CommandError(f"{option}: {exc}")


def _json(path, option):
    try:
        return json.loads(_read(path, option))
    except ValueError as exc:
        raise CommandError(f"{option}: not JSON ({exc})")


def _describe_script(old, new):
    lines = []
    old_nodes, new_nodes = scenario.nodes(old), scenario.nodes(new)
    added = sorted(set(new_nodes) - set(old_nodes))
    removed = sorted(set(old_nodes) - set(new_nodes))
    changed = sorted(n for n in set(old_nodes) & set(new_nodes) if old_nodes[n] != new_nodes[n])
    if added:
        lines.append(f"  nodes added: {', '.join(added)}")
    if removed:
        lines.append(f"  nodes removed: {', '.join(removed)}")
    if changed:
        lines.append(f"  nodes changed: {', '.join(changed)}")
    for key in ("carousel", "openline_notes", "bridge_delay_seconds", "form_fields", "tz_label", "phrases"):
        if (old or {}).get(key) != (new or {}).get(key):
            lines.append(f"  {key} changed")
    return lines or ["  (no change)"]


def _describe_homes(old, new):
    old_ids = {h.get("id") for h in homes.records(old)}
    new_ids = {h.get("id") for h in homes.records(new)}
    lines = [
        f"  price_date: {(old or {}).get('price_date')} -> {(new or {}).get('price_date')}",
        f"  records: {len(old_ids)} -> {len(new_ids)}, available with a price: {len(homes.usable(new))}",
    ]
    if new_ids - old_ids:
        lines.append(f"  added: {', '.join(sorted(str(i) for i in new_ids - old_ids))}")
    if old_ids - new_ids:
        lines.append(f"  removed: {', '.join(sorted(str(i) for i in old_ids - new_ids))}")
    return lines


class Command(BaseCommand):
    help = "Load a flow's warmup script / stock / facts / banned words from files (--apply to save)."

    def add_arguments(self, parser):
        parser.add_argument("--campaign", required=True, help="campaign_id of the flow")
        parser.add_argument("--script", default="", help="warmup_script JSON file")
        parser.add_argument("--homes", default="", help="warmup_homes JSON file (site export)")
        parser.add_argument("--facts", default="", help="warmup_facts text file")
        parser.add_argument("--banned", default="", help="warmup_banned text file, one per line")
        parser.add_argument("--apply", action="store_true", help="save (otherwise only show)")

    def handle(self, *args, **options):
        flow = WaqFlow.objects.filter(campaign_id=options["campaign"]).first()
        if flow is None:
            raise CommandError(f"no flow with campaign_id {options['campaign']}")
        updates = {}
        report = []
        if options["script"]:
            script = _json(options["script"], "--script")
            errors = scenario.validate(script)
            if errors:
                raise CommandError("--script is invalid:\n" + "\n".join(f"  {e}" for e in errors))
            if script != flow.warmup_script:
                updates["warmup_script"] = script
                report += ["warmup_script:", *_describe_script(flow.warmup_script, script)]
        if options["homes"]:
            stock = _json(options["homes"], "--homes")
            errors = homes.validate_stock(stock)
            if errors:
                raise CommandError("--homes is invalid:\n" + "\n".join(f"  {e}" for e in errors))
            if stock != flow.warmup_homes:
                updates["warmup_homes"] = stock
                report += ["warmup_homes:", *_describe_homes(flow.warmup_homes, stock)]
        if "warmup_script" in updates or "warmup_homes" in updates:
            # The prices quoted in the nodes must exist in the stock being loaded.
            errors = homes.stock_placeholder_problems(
                updates.get("warmup_script", flow.warmup_script), updates.get("warmup_homes", flow.warmup_homes)
            )
            if errors:
                raise CommandError("script and stock do not fit:\n" + "\n".join(f"  {e}" for e in errors))
        for option, field in (("facts", "warmup_facts"), ("banned", "warmup_banned")):
            if options[option]:
                text = _read(options[option], f"--{option}").strip()
                if text != getattr(flow, field):
                    updates[field] = text
                    report.append(f"{field}: {len(getattr(flow, field))} -> {len(text)} chars")
        out = self.stdout
        out.write(
            f"flow {flow.campaign_id} ({flow.name}), warmup_enabled={flow.warmup_enabled}, "
            f"whatsapp_channel_only={flow.whatsapp_channel_only}"
        )
        if not updates:
            out.write("nothing to change")
            return
        for line in report:
            out.write(line)
        if not options["apply"]:
            out.write("dry: nothing saved (add --apply)")
            return
        for field, value in updates.items():
            setattr(flow, field, value)
        flow.save(update_fields=list(updates))
        out.write(f"saved: {', '.join(updates)}")
