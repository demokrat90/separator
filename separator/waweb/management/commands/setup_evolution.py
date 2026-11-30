from django.core.management.base import BaseCommand
from separator.waweb.models import Server
import os


class Command(BaseCommand):
    """Create / update the Evolution server record from the environment.

    Runs on every start of the web container (compose/production/django/start).
    The key comes from EVOLUTION_API_KEY (the Photon .env, also passed to the
    evolution container as AUTHENTICATION_API_KEY) or AUTHENTICATION_API_KEY.
    Without a key nothing is touched: there is no default key any more (the old
    fallback 'separator-evolution-secret-key' overwrote a real key on every
    start of a web container that did not carry AUTHENTICATION_API_KEY).
    """

    help = 'Setup Evolution server in database'

    def handle(self, *args, **options):
        evolution_url = (
            os.environ.get('EVOLUTION_SERVER_URL')
            or os.environ.get('SERVER_URL')
            or 'http://evolution:8080'
        )
        api_key = os.environ.get('EVOLUTION_API_KEY') or os.environ.get('AUTHENTICATION_API_KEY')

        if not api_key:
            self.stdout.write(self.style.WARNING(
                'EVOLUTION_API_KEY / AUTHENTICATION_API_KEY not set: Evolution server record left as is.'
            ))
            return

        server, created = Server.objects.get_or_create(
            url=evolution_url,
            defaults={
                'api_key': api_key,
                'max_connections': 100,
                'groups_ignore': True,
                'always_online': False,
                'read_messages': False,
                'sync_history': False
            }
        )

        if created:
            self.stdout.write(self.style.SUCCESS(f'Successfully created Evolution server: {evolution_url}'))
        elif server.api_key != api_key:
            server.api_key = api_key
            server.save()
            self.stdout.write(self.style.SUCCESS(f'Updated API key for Evolution server: {evolution_url}'))
        else:
            self.stdout.write(self.style.SUCCESS(f'Evolution server already exists: {evolution_url}'))
