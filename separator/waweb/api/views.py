import logging
import socket
from rest_framework.viewsets import GenericViewSet
from rest_framework.response import Response
from rest_framework.permissions import BasePermission
from rest_framework.exceptions import ParseError, UnsupportedMediaType
from rest_framework.parsers import JSONParser
from separator.waweb import gate


logger = logging.getLogger("django")


class IsEvolutionService(BasePermission):
    def has_permission(self, request, view):
        try:
            evolution_ip = socket.gethostbyname('evolution')
            return request.META.get('REMOTE_ADDR') == evolution_ip
        except Exception:
            return False


class EventsHandler(GenericViewSet):
    # Only the Evolution container may post here (no user session or token:
    # nobody else can push events), and only JSON (no multipart, which would
    # be parsed into temporary files before the gate runs).
    authentication_classes = []
    permission_classes = [IsEvolutionService]
    parser_classes = [JSONParser]

    def create(self, request, *args, **kwargs):
        # The chat filter runs before anything is queued: a chat outside the
        # allowed list never reaches Celery, the database or the logs.
        try:
            gate.handle(request.data)
        except (ParseError, UnsupportedMediaType):
            # 400 is not retried by Evolution (WEBHOOK_RETRY_NON_RETRYABLE_STATUS_CODES).
            return Response("bad request", status=400)
        except Exception as exc:
            # Never the event itself in the log: it carries customer text.
            logger.error("waweb: webhook event not handled (%s)", type(exc).__name__)
            return Response("retry", status=503)
        return Response("ok")
