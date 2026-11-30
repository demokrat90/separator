import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import pytest

from separator.waweb import history
from separator.waweb.models import AllowedPhone, HistoryComment, HistoryMessage, Session

from .conftest import ALLOWED, ALLOWED_2, SECRET_TEXT, STRANGER, list_changed

pytestmark = pytest.mark.django_db

# 30.11.2026 10:00 UTC = 14:00 Dubai
TS = int(datetime(2026, 11, 30, 10, 0, tzinfo=dt_timezone.utc).timestamp())


def item(phone=ALLOWED, msg_id="H1", from_me=False, ts=TS, text="Hello"):
    return {"id": msg_id, "phone": phone, "from_me": from_me, "ts": ts, "text": text}


class FakeBitrix:
    def __init__(self):
        self.calls = []
        self.comments = {}  # id -> (deal, text)
        self.next_id = 700
        self.fail = {}
        self.foreign = []  # comments of others in the deal

    def __call__(self, appinstance, method, params=None, timeout=None, b24_user_id=None):
        self.calls.append(method)
        if method in self.fail:
            raise self.fail[method]
        if method == "crm.timeline.comment.list":
            deal = params["filter"]["ENTITY_ID"]
            rows = [{"ID": str(cid), "COMMENT": text} for cid, (d, text) in self.comments.items() if d == deal]
            return {"result": self.foreign + rows}
        if method == "crm.timeline.comment.add":
            self.next_id += 1
            self.comments[self.next_id] = (params["fields"]["ENTITY_ID"], params["fields"]["COMMENT"])
            return {"result": self.next_id}
        if method == "crm.timeline.comment.update":
            cid = params["id"]
            if cid not in self.comments:
                raise Exception(
                    'Failed to call bitrix: portal status 400, response: {"error":"NOT_FOUND"} method: x data:{}'
                )
            self.comments[cid] = (params["ownerId"], params["fields"]["COMMENT"])
            return {"result": cid}
        raise AssertionError(method)


@pytest.fixture()
def bitrix():
    return FakeBitrix()


def quiet_now():
    return datetime.now(dt_timezone.utc) + timedelta(seconds=history.PAUSE_SECONDS + 1)


def test_store_keeps_only_allowed_numbers_with_their_deal(session):
    created = history.store(
        session.pk,
        [item(), item(msg_id="H2", phone=STRANGER), item(msg_id="H3", phone=ALLOWED_2, from_me=True), item()],
    )
    assert created == 2  # the repeated H1 is not stored twice
    rows = {row.message_id: row for row in HistoryMessage.objects.filter(session=session)}
    assert set(rows) == {"H1", "H3"}
    assert rows["H1"].deal_id == 9001
    assert rows["H3"].deal_id == 9002
    assert rows["H3"].from_me


def test_store_drops_everything_when_the_filter_is_off(session):
    session.filter_mode = Session.FILTER_OFF
    session.save()
    assert history.store(session.pk, [item()]) == 0
    assert not HistoryMessage.objects.exists()


def test_dry_run_keeps_the_history_and_writes_it_once_on(session, bitrix):
    session.filter_mode = Session.FILTER_DRY_RUN
    session.save()
    assert history.store(session.pk, [item(text="Before the switch"), item(msg_id="H2", phone=STRANGER)]) == 1
    assert list(HistoryMessage.objects.values_list("message_id", flat=True)) == ["H1"]
    # dry run: nothing goes to Bitrix
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {}
    assert bitrix.calls == []
    assert not HistoryComment.objects.exists()

    session.filter_mode = Session.FILTER_ON
    session.save()
    # the switch to "on" invalidates the list: nothing is written ...
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {}
    assert bitrix.calls == []
    # ... until a refresh made after the switch
    from separator.waweb import whitelist

    whitelist.publish(session, {ALLOWED: (501, 9001), ALLOWED_2: (502, 9002)})
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.ADDED: 1}
    (deal, text), = bitrix.comments.values()
    assert deal == 9001
    assert text.endswith("Клиент\nBefore the switch")


def test_render():
    rows = [
        HistoryMessage(sent_at=datetime.fromtimestamp(TS, tz=dt_timezone.utc), from_me=False, text="Is it ready?"),
        HistoryMessage(sent_at=datetime.fromtimestamp(TS + 60, tz=dt_timezone.utc), from_me=True, text="[фото] Plan"),
        HistoryMessage(sent_at=datetime.fromtimestamp(TS + 120, tz=dt_timezone.utc), from_me=False, text=""),
    ]
    assert history.render(rows) == (
        "История WhatsApp Артёма до подключения (собрано автоматически)\n\n"
        "30.11.2026 14:00 Клиент\nIs it ready?\n\n"
        "30.11.2026 14:01 Артём\n[фото] Plan\n\n"
        "30.11.2026 14:02 Клиент\n(без текста)"
    )


def test_render_cuts_to_50000_keeping_the_newest():
    rows = [
        HistoryMessage(sent_at=datetime.fromtimestamp(TS + i, tz=dt_timezone.utc), from_me=False, text=f"{i:05d} " + "x" * 990)
        for i in range(80)
    ]
    text = history.render(rows)
    assert len(text) <= history.MAX_COMMENT
    assert text.startswith(history.HEADER + "\n\n" + history.CUT_NOTE)
    assert "00079 " in text
    assert "00000 " not in text


def test_render_one_huge_message():
    rows = [HistoryMessage(sent_at=datetime.fromtimestamp(TS, tz=dt_timezone.utc), from_me=True, text="y" * 60000)]
    text = history.render(rows)
    assert len(text) <= history.MAX_COMMENT
    assert text.startswith(history.HEADER)


def test_one_comment_per_deal_added_then_updated(session, bitrix):
    history.store(session.pk, [item(text="First")])
    result = history.sync(session.pk, call_method=bitrix, now=quiet_now())
    assert result == {history.ADDED: 1}
    comment = HistoryComment.objects.get(session=session, deal_id=9001)
    assert bitrix.comments[comment.comment_id][1].endswith("Клиент\nFirst")

    # nothing new: no Bitrix call
    bitrix.calls.clear()
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {}
    assert bitrix.calls == []

    # a later batch: the same comment is updated
    history.store(session.pk, [item(msg_id="H2", ts=TS + 60, text="Second")])
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.UPDATED: 1}
    assert len(bitrix.comments) == 1
    assert bitrix.comments[comment.comment_id][1].endswith("Клиент\nSecond")


def test_sync_waits_while_batches_keep_coming(session, bitrix):
    history.store(session.pk, [item()])
    assert history.sync(session.pk, call_method=bitrix) == {history.WAITING: 1}
    assert bitrix.calls == []


def test_lost_answer_is_adopted_not_duplicated(session, bitrix):
    history.store(session.pk, [item()])
    # our comment is already in the deal (an add whose answer was lost)
    bitrix.comments[555] = (9001, history.HEADER + "\n\nold text")
    bitrix.foreign = [{"ID": "1", "COMMENT": "Manager note"}]
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.UPDATED: 1}
    assert "crm.timeline.comment.add" not in bitrix.calls
    assert HistoryComment.objects.get(deal_id=9001).comment_id == 555


def test_deleted_comment_gets_a_new_one(session, bitrix):
    history.store(session.pk, [item()])
    history.sync(session.pk, call_method=bitrix, now=quiet_now())
    bitrix.comments.clear()  # a manager deleted it
    history.store(session.pk, [item(msg_id="H2", ts=TS + 60)])
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.ADDED: 1}
    assert len(bitrix.comments) == 1


def test_unanswered_add_is_not_repeated_at_once(session, bitrix, caplog):
    caplog.set_level(logging.DEBUG)
    history.store(session.pk, [item(text=SECRET_TEXT)])
    bitrix.fail["crm.timeline.comment.add"] = Exception(
        f"Failed to call bitrix: portal status 504, response: {{}} method: crm.timeline.comment.add data:{SECRET_TEXT}"
    )
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.RETRY: 1}
    del bitrix.fail["crm.timeline.comment.add"]
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.WAITING: 1}
    assert history.sync(
        session.pk, call_method=bitrix, now=quiet_now() + timedelta(seconds=history.ADD_SETTLE_SECONDS)
    ) == {history.ADDED: 1}
    assert SECRET_TEXT not in caplog.text
    assert ALLOWED not in caplog.text


def test_failed_search_adds_nothing(session, bitrix):
    history.store(session.pk, [item()])
    bitrix.fail["crm.timeline.comment.list"] = Exception("Failed to call bitrix: portal status 503, response: {}")
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.RETRY: 1}
    assert "crm.timeline.comment.add" not in bitrix.calls


def test_history_follows_the_current_deal_and_leaves_the_old_comment(session, bitrix):
    history.store(session.pk, [item(text="Early")])
    history.sync(session.pk, call_method=bitrix, now=quiet_now())
    (old_id, (old_deal, old_text)), = bitrix.comments.items()
    assert old_deal == 9001

    # a newer deal of the number appears in the list
    AllowedPhone.objects.filter(session=session, phone=ALLOWED).update(deal_id=9500)
    list_changed(session)
    history.store(session.pk, [item(msg_id="H2", ts=TS + 60, text="Later")])
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.ADDED: 1}
    assert bitrix.comments[old_id] == (9001, old_text)  # untouched
    new_deal, new_text = next(v for k, v in bitrix.comments.items() if k != old_id)
    assert new_deal == 9500
    assert "Early" in new_text and "Later" in new_text


def test_number_removed_from_the_list_is_not_written(session, bitrix):
    history.store(session.pk, [item(), item(msg_id="H3", phone=ALLOWED_2)])
    AllowedPhone.objects.filter(session=session, phone=ALLOWED).delete()
    list_changed(session)
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {history.ADDED: 1}
    (deal, _text), = bitrix.comments.values()
    assert deal == 9002


def test_number_no_longer_allowed_is_not_stored_even_with_earlier_history(session):
    history.store(session.pk, [item()])
    AllowedPhone.objects.filter(session=session, phone=ALLOWED).delete()
    list_changed(session)
    assert history.store(session.pk, [item(msg_id="H2", ts=TS + 60)]) == 0


def test_stale_list_writes_nothing(session, bitrix):
    history.store(session.pk, [item()])
    Session.objects.filter(pk=session.pk).update(allowed_refreshed_at=None)
    assert history.sync(session.pk, call_method=bitrix, now=quiet_now()) == {}
    assert bitrix.calls == []


def test_search_beyond_the_page_limit_is_unknown_no_add_one_alert(session, bitrix, monkeypatch):
    from separator.waq import alerts

    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda text: sent.append(text) or True)
    monkeypatch.setattr(history, "MAX_LIST_PAGES", 2)

    def endless(appinstance, method, params=None, timeout=None, b24_user_id=None):
        bitrix.calls.append(method)
        if method == "crm.timeline.comment.list":
            return {"result": [{"ID": "1", "COMMENT": "Manager note"}], "next": params["start"] + 50}
        raise AssertionError(method)

    history.store(session.pk, [item()])
    assert history.sync(session.pk, call_method=endless, now=quiet_now()) == {history.UNKNOWN: 1}
    assert history.sync(session.pk, call_method=endless, now=quiet_now()) == {history.UNKNOWN: 1}
    assert "crm.timeline.comment.add" not in bitrix.calls
    assert len(sent) == 1
    assert "9001" in sent[0] and ALLOWED not in sent[0]


def test_malformed_next_is_a_failure_not_the_end(session, bitrix):
    def broken(appinstance, method, params=None, timeout=None, b24_user_id=None):
        bitrix.calls.append(method)
        return {"result": [], "next": "50"}

    history.store(session.pk, [item()])
    assert history.sync(session.pk, call_method=broken, now=quiet_now()) == {history.RETRY: 1}
    assert "crm.timeline.comment.add" not in bitrix.calls


def test_add_is_reserved_atomically(session):
    comment = HistoryComment.objects.create(session=session, deal_id=9001)
    now = quiet_now()
    first = HistoryComment.objects.get(pk=comment.pk)
    second = HistoryComment.objects.get(pk=comment.pk)  # a parallel worker's copy
    assert history._reserve_add(first, now) is True
    assert history._reserve_add(second, now) is False
    later = now + timedelta(seconds=history.ADD_SETTLE_SECONDS + 1)
    assert history._reserve_add(second, later) is True



# ------------------------------------------------- review round 2


def test_nul_is_removed_the_rest_is_kept(session):
    from separator.waweb import gate

    raw = {
        "key": {"remoteJid": f"{ALLOWED}@s.whatsapp.net", "fromMe": False, "id": "H\x001"},
        "messageType": "imageMessage",
        "message": {"imageMessage": {"caption": "Pla\x00n"}},
        "messageTimestamp": TS,
    }
    slim = gate.history_item(raw, ALLOWED)
    assert slim["text"] == "[фото] Plan" and slim["id"] == "H1"
    # store() cleans whatever reaches it, too
    assert history.store(session.pk, [slim, item(msg_id="H\x002", text="a\x00b")]) == 2
    texts = dict(HistoryMessage.objects.values_list("message_id", "text"))
    assert texts == {"H1": "[фото] Plan", "H2": "ab"}


def two_deals(session):
    history.store(session.pk, [item(text="One"), item(msg_id="H2", phone=ALLOWED_2, text="Two")])


def test_list_change_during_the_pass_stops_it(session, bitrix):
    two_deals(session)
    real = bitrix.__call__

    def meanwhile(appinstance, method, params=None, timeout=None, b24_user_id=None):
        answer = real(appinstance, method, params, timeout, b24_user_id)
        if method == "crm.timeline.comment.add":
            Session.objects.filter(pk=session.pk).update(allowed_version=session.allowed_version + 5)
        return answer

    assert history.sync(session.pk, call_method=meanwhile, now=quiet_now()) == {history.ADDED: 1, history.STOPPED: 1}
    assert [deal for deal, _ in bitrix.comments.values()] == [9001]


@pytest.mark.parametrize("mode", [Session.FILTER_OFF, Session.FILTER_DRY_RUN])
def test_mode_change_right_before_a_write_stops_it(session, bitrix, mode):
    two_deals(session)
    real = bitrix.__call__

    def meanwhile(appinstance, method, params=None, timeout=None, b24_user_id=None):
        if method == "crm.timeline.comment.list":
            Session.objects.filter(pk=session.pk).update(filter_mode=mode)
        return real(appinstance, method, params, timeout, b24_user_id)

    assert history.sync(session.pk, call_method=meanwhile, now=quiet_now()) == {history.STOPPED: 1}
    assert "crm.timeline.comment.add" not in bitrix.calls
    assert bitrix.comments == {}


def test_guard_also_stops_an_update(session, bitrix):
    history.store(session.pk, [item(text="First")])
    history.sync(session.pk, call_method=bitrix, now=quiet_now())
    history.store(session.pk, [item(msg_id="H2", ts=TS + 60, text="Second")])
    comment = HistoryComment.objects.get(deal_id=9001)
    result = history.sync_deal(
        session, 9001, {ALLOWED}, None, bitrix, now=quiet_now(), guard=lambda: False
    )
    assert result == history.STOPPED
    assert bitrix.comments[comment.comment_id][1].endswith("First")
