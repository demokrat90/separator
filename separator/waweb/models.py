import uuid
from django.db import models
from django.conf import settings
from encrypted_fields.fields import EncryptedCharField
from separator.bitrix.models import AppInstance, Line

class Server(models.Model):
    url = models.CharField(max_length=255, unique=True, verbose_name="Server URL", help_text="http://127.0.0.1:8080")
    api_key = EncryptedCharField(max_length=2000, verbose_name="API Key")
    max_connections = models.PositiveIntegerField(default=100)
    groups_ignore = models.BooleanField(default=True)
    always_online = models.BooleanField(default=False)
    read_messages = models.BooleanField(default=False)
    sync_history = models.BooleanField(default=True)

    def __str__(self):
        return self.url

class Session(models.Model):
    session = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    server = models.ForeignKey(Server, on_delete=models.SET_NULL, related_name="sessions", null=True, blank=True)
    apikey = EncryptedCharField(max_length=2000, blank=True, null=True)
    instanceId = models.CharField(max_length=255, blank=True, null=True)
    date_end = models.DateTimeField(null=True, blank=True)
    phone = models.CharField(max_length=15, blank=True, null=True)
    groups_ignore = models.BooleanField(default=True)
    sms_service = models.BooleanField(default=True)
    status = models.CharField(max_length=15, blank=True, null=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    app_instance = models.ForeignKey(
        AppInstance, on_delete=models.SET_NULL, related_name="wawebs", null=True, blank=True)
    line = models.ForeignKey(
        Line,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name="wawebs",
    )

    # Chat filter (separator.waweb.gate): only chats with customers whose deal
    # belongs to one of allowed_responsible_ids reach Celery, the database and
    # Bitrix. off = the old behaviour (every chat), dry_run = no live message is
    # queued, only allowed/denied counters are kept, but the allowed history of
    # the link is stored (its deal comments wait for "on"), on = allowed chats
    # only.
    FILTER_OFF = "off"
    FILTER_DRY_RUN = "dry_run"
    FILTER_ON = "on"
    FILTER_CHOICES = (
        (FILTER_OFF, "off: every chat (old behaviour)"),
        (FILTER_DRY_RUN, "dry run: count live, keep allowed history, nothing to Bitrix"),
        (FILTER_ON, "on: allowed chats only"),
    )
    filter_mode = models.CharField(max_length=10, choices=FILTER_CHOICES, default=FILTER_DRY_RUN)
    allowed_responsible_ids = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Bitrix user ids, comma separated (e.g. 31,39): chats with the contacts of their deals pass.",
    )
    allowed_refreshed_at = models.DateTimeField(
        null=True, blank=True, help_text="Last successful refresh of the allowed numbers from Bitrix."
    )
    alert_chat_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Telegram chat for the 'unlinked from CRM' alert (bot WAQ_TG_TOKEN). "
        "Empty: the waq alert chat.",
    )
    status_changed_at = models.DateTimeField(null=True, blank=True)
    disconnect_alerted = models.BooleanField(default=False)

    def __str__(self):
        return f"Session: {self.session}, Phone: {self.phone or 'Not connected'}"

    def responsible_ids(self):
        """allowed_responsible_ids as a list of ints (junk is skipped)."""
        ids = []
        for part in (self.allowed_responsible_ids or "").replace(";", ",").split(","):
            part = part.strip()
            if part.isdigit() and int(part) > 0 and int(part) not in ids:
                ids.append(int(part))
        return ids


class AllowedPhone(models.Model):
    """A customer number whose chat may pass the gate: a phone of a contact of
    a deal with an allowed responsible. Digits only, as in a WhatsApp JID."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="allowed_phones")
    phone = models.CharField(max_length=20)
    contact_id = models.PositiveBigIntegerField(null=True, blank=True)
    # The newest deal (highest id) with an allowed responsible for this number.
    deal_id = models.PositiveBigIntegerField(null=True, blank=True)
    refreshed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "phone"], name="waweb_allowedphone_session_phone"),
        ]

    def __str__(self):
        return f"{self.phone} (deal {self.deal_id})"


class HistoryMessage(models.Model):
    """One message of the history WhatsApp gave on linking (messages.set), only
    from allowed chats. It is customer correspondence of a CRM lead."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="history_messages")
    phone = models.CharField(max_length=20)
    deal_id = models.PositiveBigIntegerField()
    message_id = models.CharField(max_length=128)
    from_me = models.BooleanField(default=False)
    sent_at = models.DateTimeField()
    text = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["session", "phone", "message_id", "from_me"], name="waweb_historymessage_unique"
            ),
        ]
        indexes = [models.Index(fields=["session", "deal_id"], name="waweb_history_deal_idx")]


class HistoryComment(models.Model):
    """The one timeline comment of a deal that carries the history."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="history_comments")
    deal_id = models.PositiveBigIntegerField()
    comment_id = models.PositiveBigIntegerField(null=True, blank=True)
    sha = models.CharField(max_length=64, blank=True, default="")
    last_message_id = models.PositiveBigIntegerField(default=0)
    b24_user_id = models.PositiveBigIntegerField(null=True, blank=True)
    add_attempted_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "deal_id"], name="waweb_historycomment_unique"),
        ]
