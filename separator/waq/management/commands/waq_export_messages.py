"""Export the bot's conversation journal (WaqMessage) as CSV to stdout.

    manage.py waq_export_messages --campaign 123 --since 2026-11-27 --until 2026-11-28 --deal 900001

Days are Dubai days; --until is inclusive (the whole day). Rows are sorted by
deal id, then by time.
"""

import csv
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError

from separator.waq import localtime
from separator.waq.models import WaqMessage

COLUMNS = ["time_dubai", "deal_id", "direction", "kind", "type", "text", "wamid"]

# A cell starting with one of these is a formula in Excel / Sheets (CSV injection).
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")


def safe_cell(value):
    """A cell for the CSV: prefixed with ' if it could be read as a formula, also
    after leading spaces an importer may trim (the journal keeps the text as is)."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(FORMULA_STARTS) or text.lstrip(" ").startswith(FORMULA_STARTS):
        return f"'{text}"
    return text


def _day_start(value, option):
    try:
        day = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise CommandError(f"{option}: expected YYYY-MM-DD, got {value!r}")
    return day.replace(tzinfo=ZoneInfo(localtime.DEFAULT_TZ))


class Command(BaseCommand):
    help = "Export the WAQ conversation journal as CSV (UTF-8, to stdout)."

    def add_arguments(self, parser):
        parser.add_argument("--campaign", default="", help="campaign_id")
        parser.add_argument("--since", default="", help="YYYY-MM-DD, Dubai time, from the start of the day")
        parser.add_argument("--until", default="", help="YYYY-MM-DD, Dubai time, up to the end of that day")
        parser.add_argument("--deal", default="", help="Bitrix deal id")

    def handle(self, *args, **options):
        queryset = WaqMessage.objects.all()
        if options["campaign"]:
            queryset = queryset.filter(campaign_id=options["campaign"])
        if options["deal"]:
            try:
                queryset = queryset.filter(deal_id=int(options["deal"]))
            except ValueError:
                raise CommandError(f"--deal: expected a number, got {options['deal']!r}")
        if options["since"]:
            queryset = queryset.filter(created_at__gte=_day_start(options["since"], "--since"))
        if options["until"]:
            queryset = queryset.filter(created_at__lt=_day_start(options["until"], "--until") + timedelta(days=1))

        dubai = ZoneInfo(localtime.DEFAULT_TZ)
        # "\r\n" makes csv quote any field with a bare CR or LF (no row split in Excel)
        writer = csv.writer(self.stdout, lineterminator="\r\n")
        writer.writerow(COLUMNS)
        for row in queryset.order_by("deal_id", "created_at", "id").iterator():
            writer.writerow(
                [
                    row.created_at.astimezone(dubai).strftime("%Y-%m-%d %H:%M:%S"),
                    "" if row.deal_id is None else row.deal_id,
                    safe_cell(row.direction),
                    safe_cell(row.kind),
                    safe_cell(row.msg_type),
                    safe_cell(row.text),
                    safe_cell(row.wamid),
                ]
            )
