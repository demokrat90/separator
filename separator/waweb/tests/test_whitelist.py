import logging

import pytest

from separator.waweb import whitelist
from separator.waweb.models import AllowedPhone, Session

from .conftest import ALLOWED

pytestmark = pytest.mark.django_db


class FakeBitrix:
    """crm.deal.list per responsible (paged), batch of
    crm.deal.contact.items.get / crm.contact.get."""

    def __init__(self, deals, deal_contacts, contacts, page=2):
        self.deals = deals  # {responsible: [(deal_id, primary contact)]}
        self.deal_contacts = deal_contacts  # {deal_id: [contact ids]}
        self.contacts = contacts  # {contact_id: [phone strings]}
        self.page = page
        self.calls = []
        self.fail = None
        self.batch_errors = {}

    def __call__(self, appinstance, method, params=None, timeout=None, b24_user_id=None):
        self.calls.append((method, params))
        if self.fail and self.fail(method, params):
            raise Exception(f"Failed to call bitrix: portal status 500, response: {{}} method: {method} data:{params}")
        if method == "crm.deal.list":
            rows = self.deals.get(params["filter"]["ASSIGNED_BY_ID"], [])
            start = params.get("start", 0)
            chunk = rows[start : start + self.page]
            answer = {"result": [{"ID": str(d), "CONTACT_ID": str(c) if c else None} for d, c in chunk]}
            if start + self.page < len(rows):
                answer["next"] = start + self.page
            return answer
        if method == "batch":
            result, errors = {}, {}
            for key, command in params["cmd"].items():
                if key in self.batch_errors:
                    errors[key] = self.batch_errors[key]
                    continue
                name, _, query = command.partition("?")
                item_id = int(query.split("=", 1)[1])
                if name == "crm.deal.contact.items.get":
                    result[key] = [{"CONTACT_ID": c, "IS_PRIMARY": "N"} for c in self.deal_contacts.get(item_id, [])]
                elif name == "crm.contact.get":
                    result[key] = {
                        "ID": str(item_id),
                        "PHONE": [{"ID": "1", "VALUE": v, "VALUE_TYPE": "WORK"} for v in self.contacts.get(item_id, [])],
                    }
            return {"result": {"result": result or [], "result_error": errors or []}}
        raise AssertionError(f"unexpected Bitrix call {method}")


@pytest.fixture()
def bitrix():
    return FakeBitrix(
        deals={
            31: [(100, 1), (101, 2), (105, None)],
            39: [(110, 3)],
        },
        deal_contacts={100: [1], 101: [2, 4], 105: [1], 110: [3]},
        contacts={
            1: ["+1 555 010 0001"],
            2: ["(555) 0100-0091", "00 1 555 010 0004"],
            3: ["+1-555-010-0005", "short 12"],
            4: ["+1 555 010 0006"],
        },
    )


def test_collect_takes_every_deal_of_both_responsibles(session, bitrix):
    found = whitelist.collect(bitrix, None, [31, 39])
    assert found == {
        ALLOWED: (1, 105),  # newest deal of contact 1
        "55501000091": (2, 101),
        "15550100004": (2, 101),
        "15550100005": (3, 110),
        "15550100006": (4, 101),  # secondary contact of deal 101
    }
    deal_lists = [params for method, params in bitrix.calls if method == "crm.deal.list"]
    assert {p["filter"]["ASSIGNED_BY_ID"] for p in deal_lists} == {31, 39}
    # no stage / closed filter: every deal counts
    assert all(set(p["filter"]) == {"ASSIGNED_BY_ID"} for p in deal_lists)
    assert len(deal_lists) == 3  # 31 paged (2 + 1), 39 one page


def test_refresh_replaces_the_list(session, bitrix):
    AllowedPhone.objects.create(session=session, phone="15550100099", deal_id=1, refreshed_at="2026-11-30T10:00:00Z")
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.REFRESHED
    phones = set(AllowedPhone.objects.filter(session=session).values_list("phone", flat=True))
    assert phones == {ALLOWED, "55501000091", "15550100004", "15550100005", "15550100006"}
    session.refresh_from_db()
    assert session.allowed_refreshed_at is not None


def test_failing_bitrix_keeps_the_previous_list(session, bitrix, caplog):
    caplog.set_level(logging.DEBUG)
    before = set(AllowedPhone.objects.filter(session=session).values_list("phone", flat=True))
    bitrix.fail = lambda method, params: method == "batch"
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.FAILED
    assert set(AllowedPhone.objects.filter(session=session).values_list("phone", flat=True)) == before
    assert "HTTP 500" in caplog.text
    assert "data:" not in caplog.text  # the crest request is never logged


def test_refused_batch_command_keeps_the_previous_list(session, bitrix):
    before = AllowedPhone.objects.filter(session=session).count()
    bitrix.batch_errors = {"c2": {"error": "ACCESS_DENIED", "error_description": "Access denied"}}
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.FAILED
    assert AllowedPhone.objects.filter(session=session).count() == before


def test_deleted_contact_is_skipped(session, bitrix):
    bitrix.batch_errors = {"c4": {"error": "", "error_description": "Not found"}}
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.REFRESHED
    assert not AllowedPhone.objects.filter(session=session, phone="15550100006").exists()


def test_confirmed_empty_answer_empties_the_list(session):
    # The responsibles have no deals any more: access is revoked.
    empty = FakeBitrix(deals={}, deal_contacts={}, contacts={})
    version = session.allowed_version
    assert whitelist.refresh(session, call_method=empty) == whitelist.CLEARED
    assert AllowedPhone.objects.filter(session=session).count() == 0
    session.refresh_from_db()
    assert session.allowed_version == version + 1
    assert whitelist.session_allowed_map(session) == {}


def test_no_responsibles_empties_the_list_without_bitrix(session, bitrix):
    Session.objects.filter(pk=session.pk).update(allowed_responsible_ids=" , junk")
    session.refresh_from_db()
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.CLEARED
    assert bitrix.calls == []
    assert AllowedPhone.objects.filter(session=session).count() == 0


def test_batch_command_without_an_answer_is_a_failure(session, bitrix):
    real = bitrix.__call__

    def lossy(appinstance, method, params=None, timeout=None, b24_user_id=None):
        answer = real(appinstance, method, params, timeout, b24_user_id)
        if method == "batch":
            result = answer["result"]["result"]
            result.pop(next(iter(result)))  # one command silently missing
        return answer

    before = AllowedPhone.objects.filter(session=session).count()
    assert whitelist.refresh(session, call_method=lossy) == whitelist.FAILED
    assert AllowedPhone.objects.filter(session=session).count() == before


@pytest.mark.parametrize("bad_next", ["2", 0, None, True, -5])
def test_malformed_next_is_a_failure_not_the_end(session, bitrix, bad_next):
    real = bitrix.__call__

    def broken(appinstance, method, params=None, timeout=None, b24_user_id=None):
        answer = real(appinstance, method, params, timeout, b24_user_id)
        if method == "crm.deal.list":
            answer["next"] = bad_next
        return answer

    assert whitelist.refresh(session, call_method=broken) == whitelist.FAILED
    assert AllowedPhone.objects.filter(session=session).count() == 2


def test_scope_change_during_the_export_drops_the_result(session, bitrix):
    real = bitrix.__call__

    def meanwhile(appinstance, method, params=None, timeout=None, b24_user_id=None):
        if method == "batch" and not getattr(meanwhile, "done", False):
            meanwhile.done = True
            Session.objects.filter(pk=session.pk).update(allowed_responsible_ids="31")
        return real(appinstance, method, params, timeout, b24_user_id)

    assert whitelist.refresh(session, call_method=meanwhile) == whitelist.CHANGED
    assert set(AllowedPhone.objects.filter(session=session).values_list("phone", flat=True)) == {ALLOWED, "15550100003"}


@pytest.mark.parametrize(
    "change",
    [
        lambda s, portal: setattr(s, "allowed_responsible_ids", "31"),
        lambda s, portal: setattr(s, "app_instance", None),
    ],
)
def test_scope_change_clears_the_list_at_once(session, portal, queued, change, django_capture_on_commit_callbacks):
    version = session.allowed_version
    change(session, portal)
    with django_capture_on_commit_callbacks(execute=True):
        session.save()
    assert AllowedPhone.objects.filter(session=session).count() == 0
    session.refresh_from_db()
    assert session.allowed_refreshed_at is None
    assert session.allowed_version == version + 1
    assert whitelist.session_allowed_map(session) == {}
    call, = queued
    assert call["task"] == "refresh_allowed" and call["args"] == [session.pk]


def test_line_counts_only_without_an_app_instance(session, portal, queued, django_capture_on_commit_callbacks):
    from separator.bitrix.models import Line

    other = Line.objects.create(line_id="10", connector=portal["line"].connector, portal=portal["portal"])
    with django_capture_on_commit_callbacks(execute=True):
        # connect_line after the link: the app instance is already set
        session.line = other
        session.save()
    assert AllowedPhone.objects.filter(session=session).count() == 2
    assert queued == []
    Session.objects.filter(pk=session.pk).update(app_instance=None)
    session.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        session.line = portal["line"]
        session.save()
    assert AllowedPhone.objects.filter(session=session).count() == 0
    assert [call["task"] for call in queued] == ["refresh_allowed"]


def test_other_saves_keep_the_list(session, queued, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        session.status = "close"
        session.save()
        session.filter_mode = Session.FILTER_DRY_RUN
        session.save(update_fields=["filter_mode"])
        session.allowed_responsible_ids = "39, 31"  # update_fields without it: not saved, not checked
        session.save(update_fields=["status"])
    assert AllowedPhone.objects.filter(session=session).count() == 2
    assert queued == []


def test_old_list_counts_as_empty(session, settings):
    from datetime import timedelta

    from django.utils import timezone

    settings.WAWEB_WHITELIST_MAX_AGE = 600
    assert ALLOWED in whitelist.session_allowed_map(session)
    later = timezone.now() + timedelta(seconds=601)
    assert whitelist.session_allowed_map(session, now=later) == {}


def test_stale_alert_once_per_episode(session, bitrix, monkeypatch):
    from separator.waq import alerts

    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda text: sent.append(text) or True)
    assert whitelist.alert_if_stale(session) is False  # fresh
    Session.objects.filter(pk=session.pk).update(allowed_refreshed_at=None)
    session.refresh_from_db()
    assert whitelist.alert_if_stale(session) is True
    session.refresh_from_db()
    assert whitelist.alert_if_stale(session) is False
    assert sent == [whitelist.STALE_ALERT]
    # a successful refresh ends the episode
    whitelist.refresh(session, call_method=bitrix)
    session.refresh_from_db()
    assert not session.allowed_stale_alerted


def test_responsible_ids_parsing(session):
    session.allowed_responsible_ids = "31, 39;31, x, 0"
    assert session.responsible_ids() == [31, 39]


def test_no_app_instance(session, bitrix):
    session.app_instance = None
    session.line = None
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.FAILED
    assert bitrix.calls == []


# ------------------------------------------------- review round 2


def test_a_stale_session_object_cannot_roll_the_list_back(session, bitrix):
    """A Session loaded before a publish (an admin form, a web request) and
    saved after it never puts the old version and its old list back."""
    stale = Session.objects.get(pk=session.pk)
    old_version = stale.allowed_version
    assert ALLOWED in whitelist.session_allowed_map(stale)

    # the export revokes ALLOWED (its deal is gone) and publishes a new version
    revoked = FakeBitrix(deals={31: [(110, 3)]}, deal_contacts={110: [3]}, contacts={3: ["+1-555-010-0005"]})
    assert whitelist.refresh(Session.objects.get(pk=session.pk), call_method=revoked) == whitelist.REFRESHED

    stale.status = "connecting"
    stale.save()  # an ordinary full save of the old object
    row = Session.objects.get(pk=session.pk)
    assert row.status == "connecting"
    assert row.allowed_version == old_version + 1
    assert ALLOWED not in whitelist.session_allowed_map(row)
    assert ALLOWED not in set(AllowedPhone.objects.filter(session=session).values_list("phone", flat=True))


def test_explicit_update_fields_may_name_the_state(session):
    Session.objects.filter(pk=session.pk).update(allowed_version=50)
    session.allowed_version = 7
    session.save(update_fields=["allowed_version"])  # the caller asked for it explicitly
    assert Session.objects.get(pk=session.pk).allowed_version == 7


def test_broken_contact_binding_row_fails_the_export(session, bitrix):
    bitrix.deal_contacts[101] = [2, None]
    before = AllowedPhone.objects.filter(session=session).count()
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.FAILED
    assert AllowedPhone.objects.filter(session=session).count() == before


def test_deal_gone_between_calls_drops_all_its_contacts(session, bitrix):
    # deal 110 (primary contact 3) is in crm.deal.list but NOT_FOUND in the batch
    bitrix.batch_errors = {"d110": {"error": "NOT_FOUND", "error_description": "Not found"}}
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.REFRESHED
    assert not AllowedPhone.objects.filter(session=session, phone="15550100005").exists()
    assert AllowedPhone.objects.filter(session=session, phone=ALLOWED).exists()


def test_portal_change_deletes_the_history(session, portal, queued, django_capture_on_commit_callbacks):
    from separator.bitrix.models import AppInstance, Bitrix
    from separator.waweb.models import HistoryComment, HistoryMessage

    def with_history():
        HistoryMessage.objects.create(session=session, phone=ALLOWED, deal_id=9001, message_id="H1", sent_at="2026-11-30T10:00:00Z", text="x")
        HistoryComment.objects.create(session=session, deal_id=9001, comment_id=700)

    # another app instance on the SAME portal: the history stays
    with_history()
    same_portal = AppInstance.objects.create(portal=portal["portal"], auth_status="L")
    with django_capture_on_commit_callbacks(execute=True):
        session.app_instance = same_portal
        session.save()
    assert HistoryMessage.objects.filter(session=session).count() == 1
    assert HistoryComment.objects.filter(session=session).count() == 1

    # another portal: the history and its comment records are deleted
    other = AppInstance.objects.create(portal=Bitrix.objects.create(domain="other.example.test", member_id="m2"), auth_status="L")
    with django_capture_on_commit_callbacks(execute=True):
        session.app_instance = other
        session.save()
    assert not HistoryMessage.objects.filter(session=session).exists()
    assert not HistoryComment.objects.filter(session=session).exists()

    # removing the portal altogether counts as a change too
    with_history()
    with django_capture_on_commit_callbacks(execute=True):
        session.app_instance = None
        session.line = None
        session.save()
    assert not HistoryMessage.objects.filter(session=session).exists()



# ------------------------------------------------- final review (Astra)


@pytest.mark.parametrize(
    "old, new",
    [
        (Session.FILTER_OFF, Session.FILTER_ON),
        (Session.FILTER_OFF, Session.FILTER_DRY_RUN),
        (Session.FILTER_DRY_RUN, Session.FILTER_ON),
    ],
)
def test_leaving_off_or_entering_on_invalidates_the_list(session, queued, old, new, django_capture_on_commit_callbacks):
    from separator.waweb import gate

    from .conftest import upsert, jid

    Session.objects.filter(pk=session.pk).update(filter_mode=old)
    session.refresh_from_db()
    version = session.allowed_version
    with django_capture_on_commit_callbacks(execute=True):
        session.filter_mode = new
        session.save()
    session.refresh_from_db()
    assert session.allowed_version == version + 1 and session.allowed_refreshed_at is None
    assert AllowedPhone.objects.filter(session=session).count() == 0
    assert [call["task"] for call in queued] == ["refresh_allowed"]
    # nothing passes until a refresh after the switch
    assert gate.handle(upsert(session, jid(ALLOWED))) in (gate.DROPPED, gate.COUNTED)
    assert [call["task"] for call in queued] == ["refresh_allowed"]


def test_on_to_dry_run_keeps_the_list(session, queued, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        session.filter_mode = Session.FILTER_DRY_RUN
        session.save()
    assert AllowedPhone.objects.filter(session=session).count() == 2
    assert queued == []


def test_max_age_is_two_hours_by_default():
    from django.conf import settings as django_settings

    assert django_settings.WAWEB_WHITELIST_MAX_AGE == 2 * 3600
    assert whitelist.max_age_seconds() == 2 * 3600
