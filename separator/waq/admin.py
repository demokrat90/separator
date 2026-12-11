from django.contrib import admin

from . import localtime
from .models import WaqDialogue, WaqEvent, WaqFlow, WaqLead, WaqMediaCache, WaqMessage, WaqPhone, WaqSettings


def _client_zone_text(phone, payload):
    """The customer's zone and its source; a client_timezone the site sent
    but the bot ignored is shown as well (payload is the lead's)."""
    zone, source = localtime.client_timezone_with_source(phone, payload)
    text = f"{zone.key} (by {source})"
    raw = payload.get(localtime.CLIENT_TIMEZONE_KEY) if isinstance(payload, dict) else None
    if raw not in (None, "") and source != localtime.SOURCE_BROWSER:
        text += f"; client_timezone {str(raw)[:80]!r} ignored"
    return text


@admin.register(WaqSettings)
class WaqSettingsAdmin(admin.ModelAdmin):
    list_display = ("__str__", "enabled", "autostop_active", "hourly_cap", "daily_cap", "phone")
    raw_id_fields = ("phone",)
    fieldsets = (
        ("Stop switches", {"fields": ("enabled", "autostop_active", "autostop_reason", "autostop_at")}),
        ("Caps", {"fields": ("hourly_cap", "daily_cap")}),
        (
            "Templates",
            {
                "fields": (
                    "phone",
                    "template_confirmation",
                    "template_reminder",
                    "template_language",
                    "project_fallback",
                    "button_yes_texts",
                    "button_no_texts",
                )
            },
        ),
        (
            "Timing",
            {
                "fields": (
                    "reminder_enabled",
                    "reminder_after_min",
                    "reminder_before_min",
                    "reminder_window_start",
                    "reminder_window_end",
                    "no_answer_after_hours",
                )
            },
        ),
        ("Bitrix", {"fields": ("responsible_user_id", "qualified_stage_id", "deal_category_id")}),
        (
            "Bot replies (empty = do not reply)",
            {
                "fields": (
                    "reply_qual",
                    "reply_qual_question",
                    "reply_bot",
                    "reply_not_me",
                    "reply_stop",
                    "reply_who",
                    "reply_company",
                )
            },
        ),
        ("Alerts", {"fields": ("alert_chat_id",)}),
    )

    def has_add_permission(self, request):
        return not WaqSettings.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WaqFlow)
class WaqFlowAdmin(admin.ModelAdmin):
    list_display = (
        "campaign_id",
        "name",
        "enabled",
        "warmup_enabled",
        "whatsapp_channel_only",
        "responsible_user_id",
        "qualified_stage_id",
        "test_phones",
    )
    list_filter = ("enabled", "warmup_enabled", "whatsapp_channel_only")
    search_fields = ("campaign_id", "name")
    fieldsets = (
        (None, {"fields": ("campaign_id", "name", "enabled", "whatsapp_channel_only", "test_phones")}),
        ("Bitrix", {"fields": ("responsible_user_id", "qualified_stage_id", "project_fallback")}),
        (
            "Bot replies (empty = do not reply)",
            {
                "fields": (
                    "reply_qual",
                    "reply_qual_question",
                    "reply_bot",
                    "reply_not_me",
                    "reply_stop",
                    "reply_who",
                    "reply_company",
                    "reply_clarify",
                )
            },
        ),
        (
            "Notifications",
            {
                "fields": (
                    "notify_bitrix_user_id",
                    "notify_bitrix_kinds",
                    "notify_telegram",
                    "notify_telegram_chat_id",
                    "trace_until",
                )
            },
        ),
        (
            # The script and the stock are JSON; WaqFlow.clean() refuses an
            # invalid one (scenario.validate / homes.validate_stock).
            "Warmup after Yes (сценарий прогрева)",
            {
                "classes": ("collapse",),
                "fields": (
                    "warmup_enabled",
                    "warmup_script",
                    "warmup_homes",
                    "warmup_prices_max_age_days",
                    "warmup_llm_enabled",
                    "warmup_facts",
                    "warmup_banned",
                    "warmup_disclosure",
                    "warmup_call_flow_id",
                    "warmup_call_flow_mode",
                    "warmup_call_flow_screen",
                    "warmup_booked_stage_id",
                    "warmup_booked_responsible_id",
                    "warmup_operator_ignore_ids",
                    "warmup_nudge_after_min",
                    "warmup_nudge_before_min",
                    "warmup_nudge_day_from_hour",
                    "warmup_nudge_day_to_hour",
                    "warmup_dialogue_days",
                ),
            },
        ),
    )


class WaqEventInline(admin.TabularInline):
    model = WaqEvent
    extra = 0
    fields = ("created_at", "kind", "data")
    readonly_fields = ("created_at", "kind", "data")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(WaqLead)
class WaqLeadAdmin(admin.ModelAdmin):
    list_display = (
        "deal_id",
        "state",
        "phone",
        "project",
        "form_type",
        "campaign_id",
        "received_at",
        "confirmation_sent_at",
        "reminder_sent_at",
        "replied_at",
        "outcome_source",
        "delivery_status",
    )
    list_filter = ("state", "outcome_source", "delivery_status", "form_type", "site", "wa_allowed")
    search_fields = ("deal_id", "phone", "project", "campaign_id", "confirmation_wamid", "reminder_wamid")
    readonly_fields = ("received_at", "client_time_zone")
    raw_id_fields = ("flow",)
    inlines = [WaqEventInline]

    @admin.display(description="customer time zone (warmup)")
    def client_time_zone(self, obj):
        return _client_zone_text(obj.phone, obj.payload)


@admin.register(WaqPhone)
class WaqPhoneAdmin(admin.ModelAdmin):
    list_display = ("phone", "last_contacted_at", "opted_out", "opted_out_at", "opt_out_reason")
    list_filter = ("opted_out", "opt_out_reason")
    search_fields = ("phone",)


@admin.register(WaqEvent)
class WaqEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "kind", "lead")
    list_filter = ("kind",)
    search_fields = ("lead__deal_id",)
    raw_id_fields = ("lead",)
    readonly_fields = ("created_at",)


@admin.register(WaqMessage)
class WaqMessageAdmin(admin.ModelAdmin):
    """The conversation journal: read only, no adding, changing or deleting."""

    list_display = ("created_at", "deal_id", "campaign_id", "direction", "kind", "msg_type", "short_text")
    list_filter = ("direction", "kind", "campaign_id")
    search_fields = ("deal_id",)
    ordering = ("-created_at",)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="text")
    def short_text(self, obj):
        return (obj.text or "")[:80]


@admin.register(WaqDialogue)
class WaqDialogueAdmin(admin.ModelAdmin):
    """Warmup dialogues: the state may be changed by hand (e.g. to stop the bot
    in one chat); the rest is read only."""

    list_display = ("deal_id", "state", "phone", "flow", "started_at", "last_inbound_at", "inbound_count", "llm_answers")
    list_filter = ("state",)
    search_fields = ("deal_id", "phone")
    raw_id_fields = ("lead", "flow")
    ordering = ("-started_at",)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields if field.name != "state"] + ["client_time_zone"]

    def has_add_permission(self, request):
        return False

    @admin.display(description="customer time zone (warmup)")
    def client_time_zone(self, obj):
        lead = getattr(obj, "lead", None)
        return _client_zone_text(obj.phone, lead.payload if lead is not None else None)


@admin.register(WaqMediaCache)
class WaqMediaCacheAdmin(admin.ModelAdmin):
    list_display = ("url", "phone_id", "media_id", "uploaded_at")
    search_fields = ("url",)
