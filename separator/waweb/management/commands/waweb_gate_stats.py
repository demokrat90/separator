from datetime import datetime, timedelta

from django.core.management.base import BaseCommand

from separator.waweb import gate
from separator.waweb.models import Session


class Command(BaseCommand):
    """The chat filter counters (allowed / denied, live / history) per day.
    Numbers only: no phone and no text is ever counted."""

    help = "Chat filter counters of waweb sessions for the last N days (Dubai time)"

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7)

    def handle(self, *args, **options):
        today = datetime.now(gate.COUNTER_TZ).date()
        for session in Session.objects.exclude(filter_mode=Session.FILTER_OFF).order_by("id"):
            self.stdout.write(
                f"session {session.pk} ({session.filter_mode}), allowed numbers: {session.allowed_phones.count()}, "
                f"refreshed: {session.allowed_refreshed_at or 'never'}"
            )
            for offset in range(options["days"]):
                day = (today - timedelta(days=offset)).isoformat()
                values = gate.counters(session.session, day)
                self.stdout.write(f"  {day} " + " ".join(f"{k}={v}" for k, v in values.items()))
