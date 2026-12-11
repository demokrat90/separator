"""WhatsApp lead qualification (waq).

A site sends a lead -> one confirmation template -> at most one reminder ->
the customer's reply is classified and acted upon in Bitrix.

The fork is public: nothing customer facing lives in code. Reply texts, the
responsible user, the stage and the alert chat are configured in the admin
(WaqSettings, a singleton), and all of them default to empty.
"""

from django.db import models
from django.utils import timezone


class WaqSettings(models.Model):
    SINGLETON_PK = 1

    # Manual stop. False = nothing is sent to Meta, leads are only recorded.
    enabled = models.BooleanField(default=False)
    # Automatic stop (too many negative replies). Cleared only by hand.
    autostop_active = models.BooleanField(default=False)
    autostop_reason = models.CharField(max_length=255, blank=True, default="")
    autostop_at = models.DateTimeField(null=True, blank=True)

    hourly_cap = models.PositiveIntegerField(default=10)
    daily_cap = models.PositiveIntegerField(default=30)

    phone = models.ForeignKey(
        "waba.Phone",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="Sender number for the templates and the bot replies",
    )
    template_confirmation = models.CharField(max_length=255, default="request_details_offer")
    template_reminder = models.CharField(max_length=255, default="request_reminder")
    template_language = models.CharField(max_length=16, default="en")
    # Fallback recognition of the template's quick-reply buttons by their
    # visible text, one text per line (the payload is checked first).
    button_yes_texts = models.TextField(blank=True, default="", help_text="One text per line")
    button_no_texts = models.TextField(blank=True, default="", help_text="One text per line")
    project_fallback = models.CharField(
        max_length=255, blank=True, default="", help_text="Template {{1}} when the lead has no project"
    )

    # Reminders are off until switched on in the admin.
    reminder_enabled = models.BooleanField(default=False)
    reminder_after_min = models.PositiveIntegerField(default=180)
    # No reminder later than this after the confirmation (e.g. not the next
    # morning when the evening window closed in between).
    reminder_before_min = models.PositiveIntegerField(default=240)
    reminder_window_start = models.PositiveSmallIntegerField(default=9)
    reminder_window_end = models.PositiveSmallIntegerField(default=20)
    no_answer_after_hours = models.PositiveIntegerField(default=24)

    responsible_user_id = models.PositiveIntegerField(null=True, blank=True)
    qualified_stage_id = models.CharField(max_length=64, blank=True, default="")
    deal_category_id = models.PositiveIntegerField(default=0)

    # Bot replies. Empty text = the reply is not sent, the actions still run.
    reply_qual = models.TextField(blank=True, default="")
    reply_qual_question = models.TextField(blank=True, default="")
    reply_bot = models.TextField(blank=True, default="")
    reply_not_me = models.TextField(blank=True, default="")
    reply_stop = models.TextField(blank=True, default="")
    reply_who = models.TextField(blank=True, default="", help_text="{{1}} is replaced with the project")
    reply_company = models.TextField(blank=True, default="")

    alert_chat_id = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        verbose_name = "WAQ settings"
        verbose_name_plural = "WAQ settings"

    def __str__(self):
        return "WAQ settings"

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_PK
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _created = cls.objects.get_or_create(pk=cls.SINGLETON_PK)
        return obj

    def template_for(self, kind):
        return self.template_confirmation if kind == "confirmation" else self.template_reminder


class WaqFlow(models.Model):
    """Per-campaign settings of the bot, keyed by the site's campaign_id.

    A lead that carries a known campaign_id takes its on/off switch, the
    responsible user, the stage, the template project fallback and every bot
    reply from its flow only (an empty reply = nothing is sent, the global text
    is never substituted). Sender number, template, language, buttons, caps,
    the stop list and the autostop stay global (WaqSettings).
    """

    campaign_id = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=255, blank=True, default="")
    # Switch of this flow. The global WaqSettings.enabled only governs leads
    # without a flow.
    enabled = models.BooleanField(default=False)

    responsible_user_id = models.PositiveIntegerField(null=True, blank=True)
    qualified_stage_id = models.CharField(max_length=64, blank=True, default="")
    project_fallback = models.CharField(
        max_length=255, blank=True, default="", help_text="Template {{1}} when the lead has no project"
    )

    # Bot replies. Empty text = the reply is not sent, the actions still run.
    reply_qual = models.TextField(blank=True, default="")
    reply_qual_question = models.TextField(blank=True, default="")
    reply_bot = models.TextField(blank=True, default="")
    reply_not_me = models.TextField(blank=True, default="")
    reply_stop = models.TextField(blank=True, default="")
    reply_who = models.TextField(blank=True, default="", help_text="{{1}} is replaced with the project")
    reply_company = models.TextField(blank=True, default="")
    # One clarifying question (with the template's yes / no buttons) after a
    # reply the bot did not understand. Empty = not asked.
    reply_clarify = models.TextField(blank=True, default="", help_text="{{1}} is replaced with the project")

    test_phones = models.TextField(
        blank=True,
        default="",
        help_text=(
            "E.164, one per line. If not empty, the template goes only to these numbers "
            "(not empty without a single number = to nobody)"
        ),
    )
    # On: the flow takes a lead only if its preferred_channel is empty or
    # "whatsapp" (case and spaces ignored); any other channel is blocked on
    # arrival (channel_not_whatsapp) and stays with the managers.
    # db_default: the code running before this release inserts flows without
    # this column; the database fills it.
    whatsapp_channel_only = models.BooleanField(
        default=False, db_default=False, help_text="Брать заявку, только если канал пустой или WhatsApp"
    )

    notify_bitrix_user_id = models.PositiveIntegerField(null=True, blank=True)
    # The notification kinds (notify.KINDS) that go to Bitrix, comma-separated;
    # empty = every kind. Telegram always gets every kind.
    notify_bitrix_kinds = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "Виды уведомлений в Битрикс через запятую (failed, undelivered, question, unclear, "
            "deal_not_updated, booked, human, warmup); пусто — все. Telegram получает все"
        ),
    )
    notify_telegram = models.BooleanField(default=False)
    # The only Telegram chat of this flow's notifications (they may carry the
    # customer's name, number and question). Empty = no Telegram at all: the
    # global alert chat is for technical alerts only.
    notify_telegram_chat_id = models.CharField(
        max_length=64, blank=True, default="", help_text="Telegram chat for this flow; empty = no Telegram"
    )

    # Trace lines (trace.py): while this moment is in the future, every bot
    # action on a lead of the flow is reported to the flow's Telegram chat.
    trace_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "Пока не наступила эта дата, по каждой заявке потока в Telegram-чат потока уходит "
            "строка о действии бота. Пусто — выключено"
        ),
    )

    # ---- Warmup dialogue after "Yes" (warmup.py). Off unless switched on; the
    # texts and buttons live in warmup_script, the homes in warmup_homes.
    # db_default: the code running before this release inserts flows without
    # these columns; the database fills them.
    warmup_enabled = models.BooleanField(default=False, db_default=False, help_text="После «Yes» вести сценарий прогрева")
    warmup_script = models.JSONField(default=dict, db_default={}, blank=True, help_text="Тексты и кнопки сценария (scenario.py)")
    warmup_homes = models.JSONField(default=dict, db_default={}, blank=True, help_text="Сток домов сайта (homes.py)")
    warmup_prices_max_age_days = models.PositiveIntegerField(default=14, db_default=14)
    warmup_llm_enabled = models.BooleanField(default=False, db_default=False, help_text="Свободные ответы через LLM")
    warmup_facts = models.TextField(blank=True, default="", db_default="", help_text="Факты для LLM, приватно")
    warmup_banned = models.TextField(
        blank=True, default="", db_default="", help_text="Стоп-слова, по одному в строке: ответ LLM с любым не отправляется"
    )
    warmup_disclosure = models.TextField(
        blank=True, default="", db_default="", help_text="Абзац раскрытия ИИ к первому ответу LLM; пусто — без него"
    )
    warmup_call_flow_id = models.CharField(max_length=64, blank=True, default="", db_default="", help_text="id формы WhatsApp Flow")
    warmup_call_flow_mode = models.CharField(
        max_length=16,
        choices=[("published", "published"), ("draft", "draft (только test_phones)")],
        default="published", db_default="published",
    )
    warmup_call_flow_screen = models.CharField(max_length=64, blank=True, default="", db_default="")
    warmup_booked_stage_id = models.CharField(max_length=64, blank=True, default="", db_default="")
    warmup_booked_responsible_id = models.PositiveIntegerField(null=True, blank=True)
    warmup_operator_ignore_ids = models.CharField(
        max_length=255, blank=True, default="", db_default="", help_text="id пользователей Битрикса через запятую (роботы)"
    )
    # The nudge to a silent customer (warmup.run_schedule): the latest moment
    # between last_inbound_at + after and + before that is daytime for the
    # customer (local hour day_from <= h < day_to, localtime.nudge_target).
    warmup_nudge_after_min = models.PositiveIntegerField(default=240, db_default=240)
    warmup_nudge_before_min = models.PositiveIntegerField(default=1380, db_default=1380)
    warmup_nudge_day_from_hour = models.PositiveSmallIntegerField(default=10, db_default=10)
    warmup_nudge_day_to_hour = models.PositiveSmallIntegerField(default=20, db_default=20)
    warmup_dialogue_days = models.PositiveIntegerField(default=7, db_default=7)

    class Meta:
        verbose_name = "WAQ flow"
        verbose_name_plural = "WAQ flows"

    def clean(self):
        """An invalid warmup script or stock is never saved (the same checks
        run again right before every send)."""
        from django.core.exceptions import ValidationError

        from . import homes, scenario

        errors = {}
        from . import notify

        unknown = notify.unknown_kinds(self.notify_bitrix_kinds)
        if unknown:
            errors["notify_bitrix_kinds"] = [
                f"unknown kind(s): {', '.join(unknown)}; known: {', '.join(notify.KINDS)}"
            ]
        if self.warmup_script or self.warmup_enabled:
            problems = scenario.validate(self.warmup_script)
            if problems:
                errors["warmup_script"] = problems
        if self.warmup_homes or self.warmup_enabled:
            problems = homes.validate_stock(self.warmup_homes)
            if problems:
                errors["warmup_homes"] = problems
        if "warmup_script" not in errors and isinstance(self.warmup_script, dict) and self.warmup_script:
            # Prices quoted in the nodes ({usd_<id>}...) must exist in the stock.
            problems = homes.stock_placeholder_problems(self.warmup_script, self.warmup_homes)
            if problems:
                errors["warmup_script"] = problems
        if self.warmup_nudge_after_min >= self.warmup_nudge_before_min:
            errors["warmup_nudge_before_min"] = ["must be later than warmup_nudge_after_min"]
        if self.warmup_nudge_before_min >= 24 * 60:
            errors["warmup_nudge_before_min"] = ["must be inside the 24 h window"]
        day_from, day_to = self.warmup_nudge_day_from_hour, self.warmup_nudge_day_to_hour
        if day_to is None or day_to > 24:
            errors["warmup_nudge_day_to_hour"] = ["must be 24 or less"]
        elif day_from is None or day_from < 0 or day_from >= day_to:
            errors["warmup_nudge_day_from_hour"] = ["must be 0 or more and earlier than warmup_nudge_day_to_hour"]
        elif isinstance(self.warmup_nudge_after_min, int) and isinstance(self.warmup_nudge_before_min, int):
            # +60 min: a clock change can make one night an hour longer.
            night_min = (24 - (day_to - day_from)) * 60
            need_min = night_min + 60
            window_min = self.warmup_nudge_before_min - self.warmup_nudge_after_min
            if window_min < need_min:
                errors.setdefault("warmup_nudge_before_min", []).append(
                    f"the nudge window (before - after = {window_min} min) must be at least the customer's night "
                    f"plus 60 min for a clock change ({night_min} + 60 = {need_min} min; night = outside "
                    f"{day_from}:00-{day_to}:00): it could fall entirely at night"
                )
        if errors:
            raise ValidationError(errors)

    def operator_ignore_ids(self):
        return {part.strip() for part in (self.warmup_operator_ignore_ids or "").split(",") if part.strip()}

    def __str__(self):
        return f"{self.name or 'flow'} ({self.campaign_id})"

    def test_restricted(self):
        """Test mode is on as soon as the field is not empty - even if not a
        single number could be read from it (then nobody gets the template)."""
        return bool(self.test_phones)

    def test_phone_list(self):
        """Normalized test numbers ("+" and digits), empty lines dropped."""
        result = []
        for line in (self.test_phones or "").splitlines():
            digits = "".join(ch for ch in line if ch.isdigit())
            if digits:
                result.append("+" + digits)
        return result


class WaqLead(models.Model):
    STATE_RECEIVED = "received"
    STATE_BLOCKED = "blocked"
    STATE_HELD = "held"
    STATE_CONFIRMATION_SENT = "confirmation_sent"
    # The request timed out / failed without a definite rejection: Meta may
    # have delivered it, so replies are still handled.
    STATE_CONFIRMATION_UNKNOWN = "confirmation_unknown"
    STATE_REMINDER_SENT = "reminder_sent"
    STATE_QUALIFIED = "qualified"
    STATE_NOT_LEAD = "not_lead"
    STATE_STOPPED = "stopped"
    STATE_NO_ANSWER = "no_answer"
    STATE_FAILED = "failed"
    STATE_CHOICES = [
        (STATE_RECEIVED, "received"),
        (STATE_BLOCKED, "blocked"),
        (STATE_HELD, "held (cap, manual review)"),
        (STATE_CONFIRMATION_SENT, "confirmation sent"),
        (STATE_CONFIRMATION_UNKNOWN, "confirmation outcome unknown"),
        (STATE_REMINDER_SENT, "reminder sent"),
        (STATE_QUALIFIED, "qualified"),
        (STATE_NOT_LEAD, "not a lead"),
        (STATE_STOPPED, "stopped"),
        (STATE_NO_ANSWER, "no answer"),
        (STATE_FAILED, "failed"),
    ]
    # The dialogue is over: no reply of the customer is handled any more.
    # `failed` = Meta rejected the template with a 4xx, nothing was delivered.
    REPLY_CLOSED_STATES = (
        STATE_QUALIFIED,
        STATE_NOT_LEAD,
        STATE_STOPPED,
        STATE_NO_ANSWER,
        STATE_BLOCKED,
        STATE_FAILED,
    )

    SOURCE_BUTTON = "button"
    SOURCE_LLM = "llm"
    SOURCE_MEDIA = "media"
    SOURCE_CHOICES = [
        (SOURCE_BUTTON, "button"),
        (SOURCE_LLM, "llm"),
        (SOURCE_MEDIA, "media"),
    ]

    deal_id = models.PositiveBigIntegerField(unique=True)
    phone = models.CharField(max_length=32, db_index=True)
    name = models.CharField(max_length=255, blank=True, default="")
    project = models.CharField(max_length=255, blank=True, default="")
    page_url = models.TextField(blank=True, default="")
    site = models.CharField(max_length=64, blank=True, default="")
    lang = models.CharField(max_length=16, blank=True, default="")
    form_type = models.CharField(max_length=64, blank=True, default="")
    preferred_channel = models.CharField(max_length=32, null=True, blank=True)
    wa_allowed = models.BooleanField()
    wa_reason = models.CharField(max_length=255, blank=True, default="")
    consent = models.JSONField(null=True, blank=True)
    lead_created_at = models.DateTimeField()
    received_at = models.DateTimeField(default=timezone.now)
    payload = models.JSONField(default=dict, blank=True)
    # The site's campaign id (as sent) and the flow it resolved to. A non-empty
    # campaign_id without a flow is blocked on arrival (unknown_campaign).
    campaign_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    flow = models.ForeignKey(WaqFlow, on_delete=models.SET_NULL, null=True, blank=True, related_name="leads")

    state = models.CharField(max_length=24, choices=STATE_CHOICES, default=STATE_RECEIVED, db_index=True)
    block_reason = models.CharField(max_length=255, blank=True, default="")
    # Set under the gate's locks BEFORE the Graph request: a template whose
    # attempt is recorded is never sent again, even after an error or timeout.
    confirmation_attempted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reminder_attempted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Indexed: the statuses webhook looks the lead up by it.
    confirmation_wamid = models.CharField(max_length=255, blank=True, default="", db_index=True)
    confirmation_sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    reminder_wamid = models.CharField(max_length=255, blank=True, default="")
    reminder_sent_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # The first inbound message of the customer (any type).
    replied_at = models.DateTimeField(null=True, blank=True)
    # The latest one: a flow lead that answered but is still waiting (BOT, WHO,
    # an unclear reply...) is closed a day after it.
    last_inbound_at = models.DateTimeField(null=True, blank=True)
    # When the scheduler gave up waiting. A reply that Meta timestamped before
    # this moment (queued, but not processed yet) is still handled.
    no_answer_at = models.DateTimeField(null=True, blank=True)
    outcome_source = models.CharField(max_length=16, choices=SOURCE_CHOICES, blank=True, default="")
    last_error = models.TextField(blank=True, default="")

    # Meta's delivery statuses of the confirmation (by confirmation_wamid).
    # sent -> delivered -> read never goes back; failed is final and is not
    # taken after a delivered / read.
    delivery_status = models.CharField(max_length=16, blank=True, default="")
    delivery_error_code = models.CharField(max_length=32, blank=True, default="")
    delivery_error_title = models.CharField(max_length=255, blank=True, default="")
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)
    failed_at = models.DateTimeField(null=True, blank=True)
    # When the "not delivered yet" notice went out (a flow lead, once).
    undelivered_noticed_at = models.DateTimeField(null=True, blank=True)
    # When the clarifying question was attempted (a flow lead, at most once):
    # set and committed BEFORE the Graph request and kept whatever its outcome,
    # so a lost answer or a dead worker never leads to a second one.
    clarify_sent_at = models.DateTimeField(null=True, blank=True)
    # Its wamid: a tap on its buttons (context.id) is matched to this lead.
    clarify_wamid = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        indexes = [models.Index(fields=["phone", "state"], name="waq_lead_phone_state")]

    def __str__(self):
        return f"deal {self.deal_id} ({self.state})"

    # A lead awaits the customer's reply as soon as a template was ATTEMPTED and
    # until the dialogue is closed - whatever the state says about the POST: the
    # request may still be in flight (state still `received`) or the worker may
    # have died after Meta delivered the message.
    @classmethod
    def awaiting_reply_q(cls):
        attempted = (
            models.Q(confirmation_attempted_at__isnull=False)
            | models.Q(reminder_attempted_at__isnull=False)
            | models.Q(confirmation_sent_at__isnull=False)
        )
        return attempted & ~models.Q(state__in=cls.REPLY_CLOSED_STATES)

    def awaits_reply(self):
        attempted = self.confirmation_attempted_at or self.reminder_attempted_at or self.confirmation_sent_at
        return attempted is not None and self.state not in self.REPLY_CLOSED_STATES

    def answered_before_no_answer(self, message_at):
        """In no_answer, but the customer's message (Meta time) predates the cut-off."""
        return (
            self.state == self.STATE_NO_ANSWER
            and self.no_answer_at is not None
            and message_at is not None
            and message_at < self.no_answer_at
        )

    def accepts_reply(self, message_at):
        return self.awaits_reply() or self.answered_before_no_answer(message_at)


class WaqPhone(models.Model):
    """One row per customer number: atomic dedup (30 days) and the stop list."""

    phone = models.CharField(max_length=32, unique=True)
    last_contacted_at = models.DateTimeField(null=True, blank=True)
    opted_out = models.BooleanField(default=False)
    opted_out_at = models.DateTimeField(null=True, blank=True)
    opt_out_reason = models.CharField(max_length=64, blank=True, default="")

    def __str__(self):
        return self.phone


class WaqEvent(models.Model):
    KIND_NEGATIVE_REPLY = "negative_reply"
    KIND_STOP = "stop"
    KIND_AUTOSTOP = "autostop"
    KIND_CAP = "cap"
    KIND_QUALITY = "quality"
    KIND_TEMPLATE_STATUS = "template_status"
    KIND_SEND_ERROR = "send_error"
    KIND_REPLY = "reply"  # one per processed inbound message id (dedup of Meta re-deliveries)
    KIND_LLM_ERROR = "llm_error"
    KIND_BITRIX_ERROR = "bitrix_error"
    KIND_REPLY_ERROR = "reply_error"
    KIND_MISCONFIGURED = "misconfigured"
    KIND_QUEUE_ERROR = "queue_error"
    KIND_NOTIFY_ERROR = "notify_error"  # a flow notification (Bitrix / Telegram) failed
    KIND_TRANSCRIPT = "transcript"  # the deal comment with the dialogue: its id and text hash
    # Warmup dialogue (warmup.py).
    KIND_DIALOGUE_IN = "dialogue_in"  # one per processed inbound message id of a dialogue (dedup)
    KIND_WARMUP = "warmup"  # a step of the dialogue that is not a message (blocked send, fallback...)
    KIND_OPERATOR = "operator"  # a person wrote in the open line: the bot is out

    lead = models.ForeignKey(
        WaqLead, on_delete=models.SET_NULL, null=True, blank=True, related_name="events"
    )
    kind = models.CharField(max_length=32, db_index=True)
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["kind", "created_at"], name="waq_event_kind_created")]

    def __str__(self):
        return f"{self.kind} @ {self.created_at:%Y-%m-%d %H:%M}"


class WaqMessage(models.Model):
    """The conversation journal: every message of the bot's dialogue with a lead.

    Written at four points only (see journal.py): the template, a bot reply, the
    clarifying question and an inbound message matched to a lead. Brokers'
    messages from Bitrix and unmatched inbound messages are not here. Never
    deleted automatically.
    """

    DIRECTION_IN = "in"
    DIRECTION_OUT = "out"
    DIRECTION_CHOICES = [(DIRECTION_IN, "in"), (DIRECTION_OUT, "out")]

    KIND_TEMPLATE = "template"
    KIND_REPLY = "reply"
    KIND_CLARIFY = "clarify"
    KIND_INBOUND = "inbound"
    # A message of the warmup dialogue (carousel, node, plan, form...).
    KIND_DIALOGUE = "dialogue"
    KIND_CHOICES = [
        (KIND_TEMPLATE, "template"),
        (KIND_REPLY, "reply"),
        (KIND_CLARIFY, "clarify"),
        (KIND_INBOUND, "inbound"),
        (KIND_DIALOGUE, "dialogue"),
    ]

    lead = models.ForeignKey(WaqLead, on_delete=models.SET_NULL, null=True, blank=True, related_name="messages")
    deal_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    campaign_id = models.CharField(max_length=64, blank=True, default="", db_index=True)
    direction = models.CharField(max_length=3, choices=DIRECTION_CHOICES)
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    wamid = models.CharField(max_length=255, blank=True, default="")
    # text, button, interactive, audio, image, sticker, template ...
    msg_type = models.CharField(max_length=32, blank=True, default="")
    text = models.TextField(blank=True, default="")
    media_id = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["direction", "wamid"],
                condition=~models.Q(wamid=""),
                name="waq_message_direction_wamid_uniq",
            )
        ]

    def __str__(self):
        return f"{self.direction} {self.kind} deal {self.deal_id}"


class WaqDialogue(models.Model):
    """The warmup dialogue of one qualified lead (warmup.py), one per lead.

    The bot answers inbound messages only in `active`; every other state means
    the bot is out (the customer's messages reach people in the open line
    anyway).
    """

    STATE_ACTIVE = "active"
    STATE_STOPPED = "stopped"
    STATE_OPERATOR = "operator"  # a person wrote in the open line
    STATE_BOOKED = "booked"
    STATE_FALLBACK = "fallback"  # no carousel could be built: people lead
    STATE_HUMAN = "human"  # the customer asked for a person
    STATE_CLOSED = "closed"
    STATE_CHOICES = [
        (STATE_ACTIVE, "active"),
        (STATE_STOPPED, "stopped"),
        (STATE_OPERATOR, "operator took over"),
        (STATE_BOOKED, "booked"),
        (STATE_FALLBACK, "fallback (no carousel)"),
        (STATE_HUMAN, "asked for a person"),
        (STATE_CLOSED, "closed"),
    ]
    ANSWERING_STATES = (STATE_ACTIVE,)

    lead = models.OneToOneField(WaqLead, on_delete=models.CASCADE, related_name="dialogue")
    phone = models.CharField(max_length=32, db_index=True)
    deal_id = models.PositiveBigIntegerField()
    flow = models.ForeignKey(WaqFlow, on_delete=models.SET_NULL, null=True, blank=True, related_name="dialogues")
    state = models.CharField(max_length=16, choices=STATE_CHOICES, default=STATE_ACTIVE, db_index=True)

    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    # The customer's latest message: the 24 h window is counted from it.
    last_inbound_at = models.DateTimeField()
    # Inbound messages AFTER the start ("Yes" itself is not counted).
    inbound_count = models.PositiveIntegerField(default=0)
    last_out_at = models.DateTimeField(null=True, blank=True)

    carousel_wamid = models.CharField(max_length=255, blank=True, default="")
    # Set under the row lock BEFORE the request: never a second one.
    bridge_sent_at = models.DateTimeField(null=True, blank=True)
    nudge_sent_at = models.DateTimeField(null=True, blank=True)
    holding_sent_at = models.DateTimeField(null=True, blank=True)
    stopped_at = models.DateTimeField(null=True, blank=True)
    operator_at = models.DateTimeField(null=True, blank=True)
    human_at = models.DateTimeField(null=True, blank=True)
    booked_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # {"form": {...}} or {"slot": "..."}, plus "home": the title ('' if none).
    booking = models.JSONField(default=dict, blank=True)
    # The card whose "Book a call" was tapped (kept for the booking).
    book_card_id = models.CharField(max_length=128, blank=True, default="")
    llm_answers = models.PositiveIntegerField(default=0)
    disclosed_at = models.DateTimeField(null=True, blank=True)
    homes_shown = models.JSONField(default=list, blank=True)
    communities_shown = models.JSONField(default=list, blank=True)
    # Reply buttons of the latest bot messages ({"id", "title"}): a typed text
    # equal to a title counts as that tap; an @slot title is read from here.
    last_buttons = models.JSONField(default=list, blank=True)
    # The script node of the bot's latest message ('' for a carousel, an
    # attachment or a model answer): a typed day and time right after a node
    # asking for one (the call fallback) is a call request.
    last_node = models.CharField(max_length=64, blank=True, default="")
    # The script nodes the customer has been sent: a topic already read is
    # not offered again (its button goes to an unread topic).
    seen_nodes = models.JSONField(default=list, blank=True)

    class Meta:
        indexes = [models.Index(fields=["phone", "state"], name="waq_dialogue_phone_state")]

    def __str__(self):
        return f"dialogue deal {self.deal_id} ({self.state})"


class WaqMediaCache(models.Model):
    """A Graph media id per source image URL (a webp plan converted to JPEG and
    uploaded once; Meta keeps uploaded media for 30 days, we reuse it for 25)."""

    # Media ids belong to the sender number they were uploaded to.
    phone_id = models.CharField(max_length=64)
    url = models.CharField(max_length=500)
    media_id = models.CharField(max_length=255)
    uploaded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["phone_id", "url"], name="waq_media_phone_url_uniq")]

    def __str__(self):
        return self.url
