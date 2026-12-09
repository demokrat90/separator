"""The conversation journal (WaqMessage): what is written at each point, dedup by
wamid, a failing journal never changes the gate or the reply handling, and the
CSV export. All names, numbers and texts are fictional."""

import csv
import io
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.contrib import admin as django_admin
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from separator.waba.models import Template, TemplateComponent, TemplateComponentButton
from separator.waq import classify, hooks, journal, tasks
from separator.waq import gate as gate_module
from separator.waq.gate import KIND_CONFIRMATION, KIND_REMINDER, gate
from separator.waq.models import WaqLead, WaqMessage

from .conftest import CUSTOMER, make_flow, make_flow_lead, make_lead
from .test_reply import (  # noqa: F401  (fixtures)
    bot,
    button,
    flow,
    flow_waiting_lead,
    interactive_tap,
    llm,
    notified,
    text_message,
    waiting_lead,
)

pytestmark = pytest.mark.django_db


def local_template(sender, body="Hello, we got your request about {{1}}.", labels=("Yes, please", "No, not me")):
    """The synced local copy of the confirmation template (UTILITY)."""
    template = Template.objects.create(
        id="test-template-1",
        waba=sender.waba,
        category="UTILITY",
        name="request_details_offer",
        lang="en",
        status="APPROVED",
    )
    TemplateComponent.objects.create(template=template, type="BODY", text=body, index=0)
    buttons = TemplateComponent.objects.create(template=template, type="BUTTONS", index=1)
    for index, label in enumerate(labels):
        TemplateComponentButton.objects.create(component=buttons, type="QUICK_REPLY", text=label, index=index)
    return template


def rows(**filters):
    return list(WaqMessage.objects.filter(**filters).order_by("id"))


@pytest.fixture
def committed(django_capture_on_commit_callbacks):
    """The journal writes after the commit: run the block, then what it queued."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


@contextmanager
def journal_sql():
    """SQL that only the journal runs: its own table and the template components
    (the gate itself reads only the Template table, for the marketing check)."""
    seen = []
    tables = (WaqMessage._meta.db_table, TemplateComponent._meta.db_table)

    def wrapper(execute, sql, params, many, context):
        if any(table in sql for table in tables):
            seen.append(sql)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(wrapper):
        yield seen


# ------------------------------------------------------------------ the template


def test_template_is_journaled_with_body_and_button_labels(cfg, graph, sender, committed):
    local_template(sender)
    lead = make_flow_lead(make_flow(campaign_id="90000000001"))
    with committed():
        assert gate(lead.id, KIND_CONFIRMATION).sent

    (row,) = rows()
    assert row.lead_id == lead.id
    assert row.deal_id == lead.deal_id
    assert row.campaign_id == "90000000001"
    assert (row.direction, row.kind, row.msg_type) == ("out", "template", "template")
    assert row.wamid == "wamid.TEST1"
    assert row.text == "Hello, we got your request about Test Project.\n[Yes, please] [No, not me]"
    assert row.media_id == ""
    assert row.created_at is not None


def test_template_without_a_local_copy_still_leaves_a_row(cfg, graph, committed):
    cfg.button_yes_texts = "Test Yes Label\nyes"
    cfg.button_no_texts = "Test No Label"
    cfg.save()
    lead = make_lead()
    with committed():
        assert gate(lead.id, KIND_CONFIRMATION).sent

    (row,) = rows()
    assert row.kind == "template"
    assert row.wamid == "wamid.TEST1"
    assert row.text == "[template request_details_offer] Test Project\n[Test Yes Label] [Test No Label]"


def test_template_with_the_fallback_project(cfg, graph, sender, committed):
    local_template(sender)
    lead = make_lead(project="")
    with committed():
        gate(lead.id, KIND_CONFIRMATION)
    assert rows()[0].text.startswith("Hello, we got your request about Test Project Fallback.")


def test_reminder_template_is_journaled_too(cfg, graph, hour, committed):
    lead = make_lead(
        state=WaqLead.STATE_CONFIRMATION_SENT,
        confirmation_attempted_at=timezone.now() - timedelta(minutes=190),
        confirmation_sent_at=timezone.now() - timedelta(minutes=190),
    )
    with committed():
        assert gate(lead.id, KIND_REMINDER).sent
    (row,) = rows()
    assert (row.direction, row.kind) == ("out", "template")
    assert row.wamid == "wamid.TEST1"
    assert "request_reminder" in row.text


def test_failed_template_is_not_journaled(cfg, graph, committed):
    graph.error = "Test rejection"
    lead = make_lead()
    with committed():
        assert gate(lead.id, KIND_CONFIRMATION).status == "failed"
    assert rows() == []


def test_refused_template_is_not_journaled(cfg, graph, committed):
    cfg.enabled = False
    cfg.save()
    lead = make_lead()
    with committed():
        assert not gate(lead.id, KIND_CONFIRMATION).sent
    assert rows() == []


def test_journal_failure_does_not_change_the_gate_result(cfg, graph, monkeypatch, caplog, committed):
    def boom(*args, **kwargs):
        raise DatabaseError("test: journal table is gone, text Secret Body")

    monkeypatch.setattr(WaqMessage.objects, "bulk_create", boom)
    lead = make_lead()
    with caplog.at_level(logging.INFO), committed():
        result = gate(lead.id, KIND_CONFIRMATION)

    assert result.sent and result.detail == "wamid.TEST1"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.confirmation_wamid == "wamid.TEST1"
    assert len(graph.calls) == 1
    # Only the exception type goes to the log: no message text, no customer text.
    assert "DatabaseError" in caplog.text
    assert "Secret Body" not in caplog.text
    assert "Test Project" not in caplog.text


def test_journal_text_builder_failure_does_not_change_the_gate_result(cfg, graph, monkeypatch, committed):
    monkeypatch.setattr(journal, "template_text", lambda *a, **kw: 1 / 0)
    lead = make_lead()
    with committed():
        assert gate(lead.id, KIND_CONFIRMATION).sent
    assert rows() == []


def test_no_journal_query_runs_inside_the_gate_transaction(cfg, graph, sender, django_capture_on_commit_callbacks):
    """Not a single journal query while the gate holds its locks: the row is
    written only after the gate's transaction has committed."""
    local_template(sender)
    lead = make_lead()
    with journal_sql() as seen:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            assert gate(lead.id, KIND_CONFIRMATION).sent
        assert seen == []
        assert rows() == []
        for callback in callbacks:
            callback()
    assert seen  # the journal ran its queries, after the commit
    assert [row.kind for row in rows()] == ["template"]


def test_a_database_error_in_the_journal_does_not_roll_the_gate_back(cfg, graph, sender, caplog, committed):
    """A journal query that fails IN THE DATABASE (cancelled, timed out...) must
    not abort the gate's transaction: the lead keeps its sent state and wamid."""
    local_template(sender)
    lead = make_lead()
    component_table = TemplateComponent._meta.db_table

    def fail_in_the_database(execute, sql, params, many, context):
        if component_table in sql:
            return execute("SELECT 1/0", None, False, context)  # a real database error
        return execute(sql, params, many, context)

    with caplog.at_level(logging.INFO):
        with connection.execute_wrapper(fail_in_the_database), committed():
            result = gate(lead.id, KIND_CONFIRMATION)

    assert result.sent and result.detail == "wamid.TEST1"
    lead.refresh_from_db()
    assert lead.state == WaqLead.STATE_CONFIRMATION_SENT
    assert lead.confirmation_wamid == "wamid.TEST1"
    assert rows() == []
    assert "DataError" in caplog.text


def test_template_row_takes_the_project_from_the_payload_that_was_sent(cfg, graph, sender, monkeypatch, committed):
    """The project changes between the gate's two blocks: the journal shows what
    went to Graph, not what the lead row says afterwards."""
    local_template(sender)
    lead = make_lead(project="Test Project")
    real_build = gate_module.build_template_payload

    def build_then_change(cfg_, lead_, kind):
        payload = real_build(cfg_, lead_, kind)
        WaqLead.objects.filter(pk=lead_.pk).update(project="Test Project Changed")
        return payload

    monkeypatch.setattr(gate_module, "build_template_payload", build_then_change)
    with committed():
        assert gate(lead.id, KIND_CONFIRMATION).sent

    (sent,) = graph.calls
    body = next(c for c in sent["payload"]["template"]["components"] if c["type"] == "body")
    assert body["parameters"][0]["text"] == "Test Project"
    (row,) = rows()
    assert row.text.startswith("Hello, we got your request about Test Project.")


# ------------------------------------------------------------- bot replies, inbound


def test_yes_button_journals_the_tap_and_the_reply(bot, committed):
    lead = waiting_lead(campaign_id="")
    with committed():
        assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"

    inbound, reply = rows()
    assert (inbound.direction, inbound.kind, inbound.msg_type) == ("in", "inbound", "button")
    assert inbound.text == "Test Button Label"  # the title, not the payload
    assert inbound.wamid == "wamid.B1"
    assert inbound.deal_id == lead.deal_id and inbound.lead_id == lead.id
    assert (reply.direction, reply.kind, reply.msg_type) == ("out", "reply", "text")
    assert reply.text == "QUAL-TEXT"
    assert reply.wamid == "wamid.TEST1"


def test_inbound_text_is_journaled_before_classification(bot, llm, committed):
    llm.label = classify.QUAL
    lead = waiting_lead()
    with committed():
        tasks.process_reply(lead.id, text_message("Yes, call me tomorrow,\nplease"))
    inbound = rows(direction="in")[0]
    assert (inbound.kind, inbound.msg_type, inbound.wamid) == ("inbound", "text", "wamid.T1")
    assert inbound.text == "Yes, call me tomorrow,\nplease"


def test_inbound_is_journaled_even_when_the_classifier_is_down(bot, monkeypatch, committed):
    def down(text, project):
        raise classify.ClassifierUnavailable("test outage", kind="test")

    monkeypatch.setattr(classify, "classify_text", down)
    lead = waiting_lead()
    with committed():
        assert tasks.process_reply(lead.id, text_message("hello?")) == "unclassified"
    assert [row.text for row in rows(direction="in")] == ["hello?"]


def test_media_inbound_keeps_type_media_id_and_caption(bot, flow, llm, committed):
    lead = flow_waiting_lead(flow)
    message = {"id": "wamid.IMG1", "type": "image", "media_id": "test-media-1", "caption": "Test caption, here"}
    with committed():
        tasks.process_reply(lead.id, message)

    inbound = rows(direction="in")[0]
    assert inbound.msg_type == "image"
    assert inbound.media_id == "test-media-1"
    assert inbound.text == "Test caption, here"
    assert inbound.campaign_id == flow.campaign_id


def test_audio_and_sticker_inbound(bot, flow, llm, committed):
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, {"id": "wamid.AU1", "type": "audio", "media_id": "test-media-2"})
    with committed():
        tasks.process_reply(lead.id, {"id": "wamid.ST1", "type": "sticker", "media_id": "test-media-3"})
    audio, sticker = rows(direction="in")
    assert (audio.msg_type, audio.media_id, audio.text) == ("audio", "test-media-2", "")
    assert (sticker.msg_type, sticker.media_id, sticker.text) == ("sticker", "test-media-3", "")


def test_other_types_keep_only_the_type(bot, flow, llm, committed):
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, {"id": "wamid.LOC1", "type": "location"})
    (inbound,) = rows(direction="in")
    assert (inbound.msg_type, inbound.media_id, inbound.text) == ("location", "", "")


def test_slim_message_passes_media_id_and_caption_on(bot):
    slim = hooks.slim_message({"id": "wamid.X", "type": "image", "image": {"id": "test-media-9", "caption": "Cap"}})
    assert slim["media_id"] == "test-media-9" and slim["caption"] == "Cap"
    slim = hooks.slim_message({"id": "wamid.Y", "type": "sticker", "sticker": {"id": "test-media-8"}})
    assert slim["media_id"] == "test-media-8"
    # Text and buttons keep the old shape exactly.
    assert set(hooks.slim_message({"id": "w", "type": "text", "text": {"body": "x"}})) == {
        "id", "type", "timestamp", "text", "payload",
    }


def test_slim_message_takes_media_id_and_caption_of_a_voice_message(bot):
    slim = hooks.slim_message({"id": "wamid.V1", "type": "voice", "voice": {"id": "test-media-7", "caption": "Cap"}})
    assert slim["media_id"] == "test-media-7" and slim["caption"] == "Cap"
    # A voice message whose media sits under "audio" (as Meta sends a voice note).
    slim = hooks.slim_message({"id": "wamid.V2", "type": "voice", "audio": {"id": "test-media-6", "voice": True}})
    assert slim["media_id"] == "test-media-6"


def test_voice_inbound_keeps_media_id_and_caption(bot, flow, llm, committed):
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, {"id": "wamid.VO1", "type": "voice", "media_id": "test-media-5", "caption": "Vcap"})
    (inbound,) = rows(direction="in")
    assert (inbound.msg_type, inbound.media_id, inbound.text) == ("voice", "test-media-5", "Vcap")


def test_a_tap_after_the_lead_closed_is_not_journaled(bot, flow, committed):
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, interactive_tap("waq:yes", "Test Yes Label", message_id="wamid.I1"))
    with committed():
        tasks.process_reply(lead.id, interactive_tap("waq:yes", "Test Yes Label", message_id="wamid.I2"))
    # The lead is qualified after the first tap: the second one is not processed
    # (not waiting), so only the first one is journaled.
    assert [row.wamid for row in rows(direction="in")] == ["wamid.I1"]


def test_repeated_taps_while_the_lead_still_waits_are_all_journaled(bot, flow, llm, committed):
    llm.label = classify.BOT
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, text_message("bot?", message_id="wamid.T1"))
    with committed():
        tasks.process_reply(lead.id, text_message("bot??", message_id="wamid.T2"))
    assert [row.text for row in rows(direction="in")] == ["bot?", "bot??"]


def test_a_redelivered_message_is_journaled_once(bot, flow, llm, committed):
    llm.label = classify.BOT
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, text_message("bot?", message_id="wamid.T1"))
    with committed():
        assert tasks.process_reply(lead.id, text_message("bot?", message_id="wamid.T1")) == "duplicate"
    assert len(rows(direction="in")) == 1


def test_a_message_not_matched_to_a_waiting_lead_is_not_journaled(bot, committed):
    lead = waiting_lead(state=WaqLead.STATE_QUALIFIED)
    with committed():
        assert tasks.process_reply(lead.id, text_message("hello")) == "not waiting"
    assert rows() == []


def test_failed_reply_is_not_journaled_but_the_inbound_is(bot, committed):
    bot.graph.error = "Test rejection"
    lead = waiting_lead()
    with committed():
        tasks.process_reply(lead.id, button("waq:yes"))
    assert [(row.direction, row.kind) for row in rows()] == [("in", "inbound")]


def test_journal_failure_does_not_change_the_reply_handling(bot, monkeypatch, caplog, committed):
    def boom(*args, **kwargs):
        raise DatabaseError("test: journal is gone, text Secret Body")

    monkeypatch.setattr(WaqMessage.objects, "bulk_create", boom)
    lead2 = waiting_lead()
    with caplog.at_level(logging.INFO), committed():
        assert tasks.process_reply(lead2.id, button("waq:yes", message_id="wamid.B7")) == "qualified"
    lead2.refresh_from_db()
    assert lead2.state == WaqLead.STATE_QUALIFIED
    assert "QUAL-TEXT" in [call["payload"]["text"]["body"] for call in bot.graph.calls if call["payload"]["type"] == "text"]
    assert "DatabaseError" in caplog.text
    assert "Secret Body" not in caplog.text
    assert "QUAL-TEXT" not in caplog.text


# ------------------------------------------------------------------------ clarify


def test_clarify_is_journaled_with_its_buttons(bot, flow, llm, notified, committed):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    with committed():
        assert tasks.process_reply(lead.id, text_message("hmm maybe")) == "clarified"

    inbound, clarify = rows()
    assert inbound.direction == "in" and inbound.text == "hmm maybe"
    assert (clarify.direction, clarify.kind, clarify.msg_type) == ("out", "clarify", "interactive")
    assert clarify.text == "FLOW-CLARIFY Test Project\n[Test Yes Label] [Test No Label]"
    lead.refresh_from_db()
    assert clarify.wamid == lead.clarify_wamid == "wamid.TEST1"
    assert clarify.campaign_id == flow.campaign_id


def test_clarify_failure_is_not_journaled(bot, flow, llm, notified, committed):
    llm.label = classify.UNSURE
    bot.graph.error = "Test rejection"
    lead = flow_waiting_lead(flow)
    with committed():
        tasks.process_reply(lead.id, text_message("hmm maybe"))
    assert [row.kind for row in rows()] == ["inbound"]


def test_journal_failure_does_not_change_the_clarify(bot, flow, llm, notified, monkeypatch, committed):
    llm.label = classify.UNSURE
    monkeypatch.setattr(WaqMessage.objects, "bulk_create", lambda *a, **kw: 1 / 0)
    lead = flow_waiting_lead(flow)
    with committed():
        assert tasks.process_reply(lead.id, text_message("hmm maybe")) == "clarified"
    lead.refresh_from_db()
    assert lead.clarify_wamid == "wamid.TEST1"


def test_no_journal_query_runs_inside_the_reply_transaction(bot, django_capture_on_commit_callbacks):
    lead = waiting_lead()
    with journal_sql() as seen:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            assert tasks.process_reply(lead.id, button("waq:yes")) == "qualified"
        assert seen == []
        for callback in callbacks:
            callback()
    assert seen
    inbound, reply = rows()
    (sent,) = [call["payload"] for call in bot.graph.calls if call["payload"]["type"] == "text"]
    assert reply.text == sent["text"]["body"]  # the text that went to Graph


def test_no_journal_query_runs_inside_the_clarify_transaction(bot, flow, llm, notified, django_capture_on_commit_callbacks):
    llm.label = classify.UNSURE
    lead = flow_waiting_lead(flow)
    with journal_sql() as seen:
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            assert tasks.process_reply(lead.id, text_message("hmm maybe")) == "clarified"
        assert seen == []
        for callback in callbacks:
            callback()
    assert seen
    inbound, clarify = rows()
    (sent,) = [call["payload"] for call in bot.graph.calls if call["payload"]["type"] == "interactive"]
    titles = [b["reply"]["title"] for b in sent["interactive"]["action"]["buttons"]]
    assert clarify.text == sent["interactive"]["body"]["text"] + "\n" + journal.button_line(titles)


# --------------------------------------------------------------------- dedup, model


def test_same_direction_and_wamid_is_skipped_silently(cfg, committed):
    lead = make_lead()
    with committed():
        journal.record(lead, "in", "inbound", wamid="wamid.D1", msg_type="text", text="first")
        journal.record(lead, "in", "inbound", wamid="wamid.D1", msg_type="text", text="second")
    assert [row.text for row in rows()] == ["first"]
    # The other direction may carry the same id; an empty id is never a duplicate.
    with committed():
        journal.record(lead, "out", "reply", wamid="wamid.D1", msg_type="text", text="out")
        journal.record(lead, "out", "reply", wamid="", msg_type="text", text="a")
        journal.record(lead, "out", "reply", wamid="", msg_type="text", text="b")
    assert len(rows()) == 4


def test_a_duplicate_inside_a_transaction_does_not_poison_it(cfg, committed):
    lead = make_lead()
    with committed():
        with transaction.atomic():
            journal.record(lead, "in", "inbound", wamid="wamid.D2", msg_type="text", text="x")
            journal.record(lead, "in", "inbound", wamid="wamid.D2", msg_type="text", text="y")
            make_lead()  # still usable
    assert len(rows()) == 1


def test_a_duplicate_raises_no_database_error_at_all(cfg, committed):
    """PostgreSQL logs a failed statement with its text (log_min_error_statement):
    the expected duplicate must not fail at the database level at all."""
    lead = make_lead()
    failed = []
    statements = []

    def wrapper(execute, sql, params, many, context):
        try:
            statements.append(sql)
            return execute(sql, params, many, context)
        except Exception as exc:
            failed.append(type(exc).__name__)
            raise

    with connection.execute_wrapper(wrapper):
        with committed():
            journal.record(lead, "in", "inbound", wamid="wamid.D3", msg_type="text", text="Secret first")
        with committed():
            journal.record(lead, "in", "inbound", wamid="wamid.D3", msg_type="text", text="Secret again")
    assert failed == []
    assert not any("ROLLBACK TO SAVEPOINT" in sql for sql in statements)
    assert any("ON CONFLICT DO NOTHING" in sql for sql in statements)
    assert [row.text for row in rows()] == ["Secret first"]


def test_the_migration_only_adds(cfg):
    from django.db.migrations.loader import MigrationLoader

    loader = MigrationLoader(None, ignore_no_migrations=True)
    # The journal's own migration (a later one, 0013_warmup, also only adds).
    migration = loader.disk_migrations[("waq", "0012_waqmessage")]
    assert {type(op).__name__ for op in migration.operations} == {"CreateModel"}


# -------------------------------------------------------------------------- admin


def test_admin_list_is_read_only(rf):
    model_admin = django_admin.site._registry[WaqMessage]
    request = rf.get("/")
    assert model_admin.has_add_permission(request) is False
    assert model_admin.has_change_permission(request) is False
    assert model_admin.has_delete_permission(request) is False
    assert set(model_admin.list_filter) == {"direction", "kind", "campaign_id"}
    assert "deal_id" in model_admin.search_fields


# ------------------------------------------------------------------------- export


DUBAI_NOW = datetime(2026, 11, 27, 8, 5, 9, tzinfo=dt_timezone.utc)  # 12:05:09 in Dubai


def make_message(deal_id, hours=0, **overrides):
    values = {
        "deal_id": deal_id,
        "campaign_id": "90000000001",
        "direction": "out",
        "kind": "reply",
        "msg_type": "text",
        "text": "Test text",
        "wamid": "",
    }
    values.update(overrides)
    message = WaqMessage.objects.create(**values)
    WaqMessage.objects.filter(pk=message.pk).update(created_at=DUBAI_NOW + timedelta(hours=hours))
    return message


def export(*args):
    out = io.StringIO()
    call_command("waq_export_messages", *args, stdout=out)
    return list(csv.reader(io.StringIO(out.getvalue())))


def test_export_columns_time_in_dubai_and_csv_escaping(db):
    make_message(
        900001,
        direction="out",
        kind="template",
        msg_type="template",
        text="Hello, Test Project\n[Yes, please] [No]",
        wamid="wamid.TEST1",
    )
    table = export()
    assert table[0] == ["time_dubai", "deal_id", "direction", "kind", "type", "text", "wamid"]
    assert table[1] == [
        "2026-11-27 12:05:09",
        "900001",
        "out",
        "template",
        "template",
        "Hello, Test Project\n[Yes, please] [No]",
        "wamid.TEST1",
    ]
    out = io.StringIO()
    call_command("waq_export_messages", stdout=out)
    # An example line of the real output (text with a comma and a line break is quoted).
    assert out.getvalue().splitlines()[1] == '2026-11-27 12:05:09,900001,out,template,template,"Hello, Test Project'


def test_export_is_sorted_by_deal_then_time(db):
    make_message(900002, hours=0, text="d2-first")
    make_message(900001, hours=5, text="d1-late")
    make_message(900001, hours=1, text="d1-early")
    make_message(900002, hours=2, text="d2-second")
    assert [row[5] for row in export()[1:]] == ["d1-early", "d1-late", "d2-first", "d2-second"]


def test_export_filters(db):
    make_message(900001, hours=0, text="a")
    make_message(900002, hours=0, text="b", campaign_id="90000000002")
    make_message(900001, hours=24, text="c")  # 28 Nov 12:05 Dubai
    make_message(900001, hours=48, text="d")  # 29 Nov

    assert [r[5] for r in export("--campaign", "90000000002")[1:]] == ["b"]
    assert [r[5] for r in export("--deal", "900001")[1:]] == ["a", "c", "d"]
    assert [r[5] for r in export("--since", "2026-11-28")[1:]] == ["c", "d"]
    # --until is inclusive: the whole day, Dubai time.
    assert [r[5] for r in export("--since", "2026-11-27", "--until", "2026-11-28")[1:]] == ["a", "c", "b"]
    assert [r[5] for r in export("--until", "2026-11-27")[1:]] == ["a", "b"]


def test_export_day_boundaries_follow_dubai_time(db):
    # 2026-11-27 20:30 UTC is 28 Nov 00:30 in Dubai.
    message = make_message(900001, text="late")
    WaqMessage.objects.filter(pk=message.pk).update(created_at=datetime(2026, 11, 27, 20, 30, tzinfo=dt_timezone.utc))
    assert export("--until", "2026-11-27")[1:] == []
    (row,) = export("--since", "2026-11-28")[1:]
    assert row[0] == "2026-11-28 00:30:00"


def test_export_rejects_a_bad_date(db):
    from django.core.management.base import CommandError

    with pytest.raises(CommandError):
        export("--since", "27.11.2026")


def test_export_defuses_formulas_in_the_text_column(db):
    texts = ["=1+1", "+971 Test", "-Test", "@Test", "\tTest", "Plain = text"]
    for index, text in enumerate(texts):
        make_message(900001, hours=index, text=text)
    exported = [row[5] for row in export()[1:]]
    assert exported == ["'=1+1", "'+971 Test", "'-Test", "'@Test", "'\tTest", "Plain = text"]
    # The journal itself keeps the text as written.
    assert list(WaqMessage.objects.order_by("created_at").values_list("text", flat=True)) == texts


def test_export_defuses_a_text_starting_with_a_carriage_return(db):
    make_message(900001, text="\rTest")
    out = io.StringIO()
    call_command("waq_export_messages", stdout=out)
    # The field is quoted (a bare CR cannot split the row) and defused with "'".
    assert ',"\'\rTest",' in out.getvalue()
    rows = list(csv.reader(io.StringIO(out.getvalue())))
    assert len(rows) == 2 and rows[1][5] == "'\rTest"
    assert WaqMessage.objects.get().text == "\rTest"


# ------------------------------------------------------------- celery task events


@pytest.mark.parametrize("task_name", ["process_reply", "process_status", "deliver_alert", "deliver_trace"])
def test_publish_hides_the_arguments_from_task_events(monkeypatch, task_name):
    task = getattr(tasks, task_name)
    calls = []
    monkeypatch.setattr(task, "apply_async", lambda *a, **kw: calls.append(kw))
    hooks.publish(task, [1, {"id": "wamid.P1", "type": "image", "caption": "Secret Caption"}])
    (kwargs,) = calls
    assert kwargs["argsrepr"] == "(redacted)"
    assert kwargs["kwargsrepr"] == "{}"


def test_published_message_headers_carry_no_customer_text(cfg, monkeypatch):
    """A real kombu publish (in-memory broker): what task-sent / task-received
    events show comes from these headers."""
    from celery.signals import before_task_publish

    app = tasks.process_reply.app
    real_connection_for_write = app.connection_for_write
    monkeypatch.setattr(app, "connection_for_write", lambda *a, **kw: real_connection_for_write("memory://", **kw))
    seen = []

    def on_publish(sender=None, headers=None, **kwargs):
        seen.append(dict(headers or {}))

    before_task_publish.connect(on_publish, weak=False)
    try:
        hooks.publish(tasks.process_reply, [1, {"id": "wamid.P2", "type": "image", "caption": "Secret Caption"}])
    finally:
        before_task_publish.disconnect(on_publish)
    (headers,) = seen
    assert headers["argsrepr"] == "(redacted)"
    assert headers["kwargsrepr"] == "{}"
    assert "Secret Caption" not in repr(headers)


# ------------------------------------------------------------- second review pass


@pytest.mark.parametrize("text", ["\n=1+1", "  =HYPERLINK(1)", " -2", "=cmd"])
def test_export_defuses_newline_and_space_led_formulas(db, text):
    make_message(900001, text=text)
    rows = export()
    assert rows[1][5] == "'" + text


def test_export_defuses_type_and_wamid_columns_too(db):
    msg = make_message(900001, text="ok")
    WaqMessage.objects.filter(pk=msg.pk).update(msg_type="=x", wamid="+y")
    rows = export()
    assert rows[1][4] == "'=x" and rows[1][6] == "'+y"


def test_status_replay_is_registered_before_the_journal_row(cfg, graph, sender, django_capture_on_commit_callbacks, monkeypatch):
    order = []
    monkeypatch.setattr(hooks, "replay_parked_status", lambda *a: order.append("replay"))
    monkeypatch.setattr(journal, "_write", lambda build: order.append("journal"))
    lead = make_lead()
    with django_capture_on_commit_callbacks(execute=True):
        assert gate(lead.id, KIND_CONFIRMATION).status == "sent"
    assert order == ["replay", "journal"]
