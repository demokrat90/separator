import logging

import pytest

from separator.waweb import whitelist
from separator.waweb.models import AllowedPhone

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


def test_empty_answer_does_not_wipe_a_list(session):
    empty = FakeBitrix(deals={}, deal_contacts={}, contacts={})
    assert whitelist.refresh(session, call_method=empty) == whitelist.KEPT
    assert AllowedPhone.objects.filter(session=session).count() == 2


def test_no_responsibles_no_refresh(session, bitrix):
    session.allowed_responsible_ids = " , junk"
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.SKIPPED
    assert bitrix.calls == []


def test_responsible_ids_parsing(session):
    session.allowed_responsible_ids = "31, 39;31, x, 0"
    assert session.responsible_ids() == [31, 39]


def test_no_app_instance(session, bitrix):
    session.app_instance = None
    session.line = None
    assert whitelist.refresh(session, call_method=bitrix) == whitelist.FAILED
    assert bitrix.calls == []
