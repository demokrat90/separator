"""The nudge to a silent customer goes only in the customer's daytime:
localtime.nudge_target (the latest daytime moment of the window), the send
decision (warmup.nudge_status) and run_schedule with a fixed clock. Every
Graph call is a fake."""

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from django.core.exceptions import ValidationError

from separator.waq import localtime, warmup
from separator.waq.models import WaqEvent, WaqFlow

from .conftest import make_flow
from .test_reply import bot, notified  # noqa: F401
from .test_warmup import (  # noqa: F401
    SALALAH_VILLA,
    body_of,
    clock,
    dialogue_for,
    last,
    node_text,
    payloads,
    queued,
    uploads,
    w,
    wflow,
)

AFTER, BEFORE, DAY_FROM, DAY_TO = 240, 1380, 10, 20
DEFAULTS = SimpleNamespace(
    warmup_nudge_after_min=AFTER,
    warmup_nudge_before_min=BEFORE,
    warmup_nudge_day_from_hour=DAY_FROM,
    warmup_nudge_day_to_hour=DAY_TO,
)
CITIES = ("Europe/London", "Asia/Dubai", "Europe/Moscow", "Australia/Sydney", "America/Los_Angeles")
# Winter and summer in the north (Sydney: the other way round).
SEASONS = {"january": date(2026, 1, 14), "july": date(2026, 7, 15)}
STEP = timedelta(minutes=5)


def local(zone_name, day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(zone_name))


def daytime_by_hour(moment, zone, day_from=DAY_FROM, day_to=DAY_TO):
    """Independent of localtime.is_daytime: the local hour, plus the exact
    end of the day (to:00) itself."""
    clock_time = moment.astimezone(zone)
    if day_from <= clock_time.hour < day_to:
        return True
    end = (clock_time.hour, clock_time.minute, clock_time.second, clock_time.microsecond)
    return end == (day_to % 24, 0, 0, 0)


def target_of(last_inbound_at, zone):
    return localtime.nudge_target(last_inbound_at, zone, AFTER, BEFORE, DAY_FROM, DAY_TO)


def assert_latest_daytime_moment(last_inbound_at, zone):
    """target: daytime, inside [earliest, latest], and nothing later is daytime."""
    earliest = last_inbound_at + timedelta(minutes=AFTER)
    latest = last_inbound_at + timedelta(minutes=BEFORE)
    target = target_of(last_inbound_at, zone)
    assert target is not None, last_inbound_at
    assert earliest <= target <= latest, (last_inbound_at, target)
    assert daytime_by_hour(target, zone), (last_inbound_at, target.astimezone(zone))
    moment = target + STEP
    while moment <= latest:
        assert not daytime_by_hour(moment, zone), (last_inbound_at, target.astimezone(zone), moment.astimezone(zone))
        moment += STEP
    return target


# ------------------------------------------------------------ pure function


@pytest.mark.parametrize("hour", range(24))
@pytest.mark.parametrize("season", sorted(SEASONS))
@pytest.mark.parametrize("city", CITIES)
def test_target_is_the_latest_daytime_moment(city, season, hour):
    zone = ZoneInfo(city)
    assert_latest_daytime_moment(local(city, SEASONS[season], hour), zone)
    assert_latest_daytime_moment(local(city, SEASONS[season], hour, 30), zone)


@pytest.mark.parametrize(
    "silent_since, expected",
    [
        ((2026, 1, 14, 9, 0), (2026, 1, 14, 20, 0)),  # not at 06:00 the next morning
        ((2026, 1, 14, 23, 0), (2026, 1, 15, 20, 0)),  # latest 22:00 is night: the day's end before it
        ((2026, 1, 14, 12, 0), (2026, 1, 15, 11, 0)),  # latest 11:00 is daytime
    ],
)
def test_reference_examples_london(silent_since, expected):
    zone = ZoneInfo("Europe/London")
    last_inbound_at = datetime(*silent_since, tzinfo=zone)
    target = target_of(last_inbound_at, zone)
    assert target == datetime(*expected, tzinfo=zone)
    assert target.tzinfo is not None and target.utcoffset() == timedelta(0)  # UTC
    # Sent in the first run within 20 minutes before it, never after it.
    assert warmup.nudge_status(target - timedelta(minutes=21), last_inbound_at, zone, DEFAULTS)[0] == warmup.NUDGE_WAIT
    assert warmup.nudge_status(target - timedelta(minutes=20), last_inbound_at, zone, DEFAULTS)[0] == warmup.NUDGE_DUE
    assert warmup.nudge_status(target, last_inbound_at, zone, DEFAULTS)[0] == warmup.NUDGE_DUE
    assert warmup.nudge_status(target + timedelta(seconds=1), last_inbound_at, zone, DEFAULTS)[0] == warmup.NUDGE_MISSED


@pytest.mark.parametrize(
    "silent_since, expected",
    [
        ((2026, 1, 14, 11, 5), (2026, 1, 14, 20, 0)),  # latest 10:05 is 5 min into the day: 20:00 the same day
        ((2026, 1, 14, 11, 20), (2026, 1, 15, 10, 20)),  # exactly 20 min into the day: not less, latest itself
        ((2026, 1, 14, 12, 0), (2026, 1, 15, 11, 0)),  # as before
    ],
)
def test_short_morning_stretch_moves_the_target_to_the_previous_day_end(silent_since, expected):
    zone = ZoneInfo("Europe/London")
    last_inbound_at = datetime(*silent_since, tzinfo=zone)
    lead = timedelta(minutes=20)
    target = localtime.nudge_target(last_inbound_at, zone, AFTER, BEFORE, DAY_FROM, DAY_TO, min_stretch=lead)
    assert target == datetime(*expected, tzinfo=zone)
    # The same call without min_stretch keeps the old rule.
    assert target_of(last_inbound_at, zone) == last_inbound_at + timedelta(minutes=BEFORE)
    # The flow's rule (warmup.nudge_moment) passes NUDGE_LEAD.
    assert warmup.nudge_moment(last_inbound_at, zone, DEFAULTS) == target


@pytest.mark.parametrize("minute", (0, 5, 19, 20, 40))
@pytest.mark.parametrize("hour", range(24))
@pytest.mark.parametrize("season", sorted(SEASONS))
@pytest.mark.parametrize("city", CITIES)
def test_min_stretch_target_is_daytime_inside_the_window_and_not_too_early_in_the_day(city, season, hour, minute):
    zone = ZoneInfo(city)
    lead = timedelta(minutes=20)
    last_inbound_at = local(city, SEASONS[season], hour, minute)
    earliest = last_inbound_at + timedelta(minutes=AFTER)
    latest = last_inbound_at + timedelta(minutes=BEFORE)
    target = localtime.nudge_target(last_inbound_at, zone, AFTER, BEFORE, DAY_FROM, DAY_TO, min_stretch=lead)
    assert target is not None
    assert earliest <= target <= latest, (last_inbound_at, target)
    assert daytime_by_hour(target, zone), (last_inbound_at, target.astimezone(zone))
    target_local = target.astimezone(zone)
    day_start = local(city, target_local.date(), DAY_FROM)
    previous_end = local(city, target_local.date() - timedelta(days=1), DAY_TO)
    assert target - day_start >= lead or previous_end < earliest, (last_inbound_at, target_local)


def test_due_only_in_daytime_inside_the_window_every_city_and_hour():
    """For every moment of the scan: due -> daytime, earliest <= now <= latest,
    target - 20 min <= now <= target; and a 5-minute schedule finds a due run."""
    for city in CITIES:
        zone = ZoneInfo(city)
        for day in SEASONS.values():
            for hour in range(24):
                last_inbound_at = local(city, day, hour, 7)
                earliest = last_inbound_at + timedelta(minutes=AFTER)
                latest = last_inbound_at + timedelta(minutes=BEFORE)
                due_runs = 0
                now = last_inbound_at
                while now <= last_inbound_at + timedelta(hours=24):
                    status, target = warmup.nudge_status(now, last_inbound_at, zone, DEFAULTS)
                    if status == warmup.NUDGE_DUE:
                        due_runs += 1
                        assert earliest <= now <= latest and target - warmup.NUDGE_LEAD <= now <= target
                        assert daytime_by_hour(now, zone), (city, last_inbound_at, now.astimezone(zone))
                    if now > latest:
                        assert status == warmup.NUDGE_MISSED
                    now += STEP
                assert due_runs >= 1, (city, last_inbound_at)


# ------------------------------------------------------ clock changes (DST)

DST_DAYS = [
    ("Europe/London", date(2026, 3, 29)),  # 01:00 -> 02:00
    ("Europe/London", date(2026, 10, 25)),  # 02:00 -> 01:00
    ("America/Los_Angeles", date(2026, 3, 8)),  # 02:00 -> 03:00
    ("America/Los_Angeles", date(2026, 11, 1)),  # 02:00 -> 01:00
]


@pytest.mark.parametrize("city, change_day", DST_DAYS)
def test_clock_change_days(city, change_day):
    """Silent since every half hour of the day before and the day of the
    change: the moment is daytime local, not after latest, the latest one;
    a due run is never at night and never after latest."""
    zone = ZoneInfo(city)
    start = local(city, change_day - timedelta(days=1), 0).astimezone(dt_timezone.utc)
    for half_hours in range(2 * 48):
        last_inbound_at = start + timedelta(minutes=30 * half_hours)
        latest = last_inbound_at + timedelta(minutes=BEFORE)
        target = assert_latest_daytime_moment(last_inbound_at, zone)
        assert target <= latest
        for minutes in range(0, 24 * 60, 5):
            now = last_inbound_at + timedelta(minutes=minutes)
            if warmup.nudge_status(now, last_inbound_at, zone, DEFAULTS)[0] == warmup.NUDGE_DUE:
                assert daytime_by_hour(now, zone) and now <= latest, (last_inbound_at, now.astimezone(zone))


def test_day_end_is_the_local_wall_clock_on_a_clock_change_day():
    """London 25.10.2026 (BST -> GMT at 02:00): silent since 23:00 BST on the
    24th -> 20:00 GMT on the 25th = 20:00 UTC (not 19:00 UTC)."""
    zone = ZoneInfo("Europe/London")
    target = target_of(datetime(2026, 10, 24, 23, 0, tzinfo=zone), zone)
    assert target == datetime(2026, 10, 25, 20, 0, tzinfo=dt_timezone.utc)
    zone = ZoneInfo("America/Los_Angeles")  # PST -> PDT on 08.03.2026
    target = target_of(datetime(2026, 3, 7, 23, 0, tzinfo=zone), zone)
    assert target == datetime(2026, 3, 8, 20, 0, tzinfo=zone) == datetime(2026, 3, 9, 3, 0, tzinfo=dt_timezone.utc)


def test_day_to_24_is_midnight_of_the_next_day():
    zone = ZoneInfo("Europe/London")
    last_inbound_at = datetime(2026, 1, 14, 2, 0, tzinfo=zone)  # latest 01:00 on the 15th: night
    target = localtime.nudge_target(last_inbound_at, zone, 60, 1380, 8, 24)
    assert target == datetime(2026, 1, 15, 0, 0, tzinfo=zone)
    assert localtime.is_daytime(target, zone, 8, 24)
    assert not localtime.is_daytime(target + timedelta(seconds=1), zone, 8, 24)


def test_no_daytime_moment_gives_none():
    """A window shorter than the night (refused by WaqFlow.clean) can fall
    entirely at night: no moment, never sent."""
    zone = ZoneInfo("Europe/London")
    last_inbound_at = datetime(2026, 1, 14, 21, 0, tzinfo=zone)  # 21:00 + 1 h ... + 3 h: night
    assert localtime.nudge_target(last_inbound_at, zone, 60, 180, DAY_FROM, DAY_TO) is None
    flow = SimpleNamespace(**{**vars(DEFAULTS), "warmup_nudge_after_min": 60, "warmup_nudge_before_min": 180})
    assert warmup.nudge_status(last_inbound_at + timedelta(minutes=90), last_inbound_at, zone, flow)[0] == (
        warmup.NUDGE_MISSED
    )


# ------------------------------------------------------------- run_schedule

LONDON = "Europe/London"


def in_zone(zone_name, **fields):
    return {"payload": {**SALALAH_VILLA, "client_timezone": zone_name}, **fields}


def nudge_events(dialogue):
    return list(WaqEvent.objects.filter(lead=dialogue.lead, kind=WaqEvent.KIND_WARMUP, data__step="nudge_missed"))


def test_schedule_waits_sends_once_in_the_lead_and_never_repeats(w, clock):
    """Silent since 09:00 London: 19:35 nothing, 19:45 the nudge, 19:50 and
    19:55 nothing more."""
    dialogue = dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 9)))
    clock.moment = local(LONDON, SEASONS["january"], 19, 35)
    assert warmup.run_schedule()["nudged"] == 0
    assert payloads(w.bot) == []
    clock.moment = local(LONDON, SEASONS["january"], 19, 45)
    assert warmup.run_schedule()["nudged"] == 1
    assert body_of(last(w.bot)) == node_text(w.flow, "nudge")
    for minute in (50, 55):
        clock.moment = local(LONDON, SEASONS["january"], 19, minute)
        assert warmup.run_schedule()["nudged"] == 0
    assert len(payloads(w.bot)) == 1
    dialogue.refresh_from_db()
    assert dialogue.nudge_sent_at == local(LONDON, SEASONS["january"], 19, 45)
    assert nudge_events(dialogue) == []


@pytest.mark.parametrize(
    "now",
    [
        (2026, 1, 14, 20, 5),  # just after the moment (20:00)
        (2026, 1, 14, 23, 30),  # night
        (2026, 1, 15, 6, 0),  # night, the old rule's time (21 h)
        (2026, 1, 15, 8, 5),  # after latest (08:00), still inside the 24 h window
    ],
)
def test_schedule_after_the_moment_never_sends_and_records_it_once(w, clock, now):
    dialogue = dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 9)))
    clock.moment = datetime(*now, tzinfo=ZoneInfo(LONDON))
    assert warmup.run_schedule()["nudged"] == 0
    clock.moment += timedelta(minutes=5)
    assert warmup.run_schedule()["nudged"] == 0
    assert payloads(w.bot) == []
    dialogue.refresh_from_db()
    assert dialogue.nudge_sent_at is None
    events = nudge_events(dialogue)
    assert len(events) == 1
    assert events[0].data["target_local"] == "2026-01-14 20:00" and events[0].data["zone"] == LONDON


def test_the_moment_is_checked_again_right_before_the_request(w, clock):
    """tasks.run_schedule passes the run's start time; the send happens later
    (reminders first): at 20:01 the 20:00 moment is gone, nothing is sent and
    nothing is claimed."""
    dialogue = dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 9)))
    clock.moment = local(LONDON, SEASONS["january"], 20, 1)
    assert warmup.run_schedule(now=local(LONDON, SEASONS["january"], 19, 55))["nudged"] == 0
    assert payloads(w.bot) == []
    dialogue.refresh_from_db()
    assert dialogue.nudge_sent_at is None
    assert warmup.nudge(dialogue.id) == warmup.BLOCKED


def test_schedule_does_not_send_at_night_before_a_morning_moment(w, clock):
    """Silent since 12:00: the moment is 11:00 the next day; at 06:00 (inside
    the old 20.5-22.5 h rule) and at 10:35 nothing, at 10:45 the nudge."""
    dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 12)))
    for hour, minute, sent in ((6, 0, 0), (9, 55, 0), (10, 35, 0), (10, 45, 1)):
        clock.moment = local(LONDON, date(2026, 1, 15), hour, minute)
        assert warmup.run_schedule()["nudged"] == sent, (hour, minute)


def test_schedule_short_morning_stretch_sends_the_evening_before_and_not_the_next_morning(w, clock):
    """Silent since 11:05: latest would be 10:05 the next day (5 min into the
    day), so the moment is 20:00 the same day: 19:45 sends; at 10:02 the next
    day nothing more goes."""
    dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 11, 5)))
    clock.moment = local(LONDON, SEASONS["january"], 19, 45)
    assert warmup.run_schedule()["nudged"] == 1
    clock.moment = local(LONDON, date(2026, 1, 15), 10, 2)
    assert warmup.run_schedule()["nudged"] == 0
    assert len(payloads(w.bot)) == 1


def test_not_yet_due_dialogues_do_not_use_up_the_limit(w, clock, monkeypatch):
    """Older dialogues in Los Angeles wait (their moment is 20:00 LA), the
    younger London one is due: it is sent although the limit is 2."""
    monkeypatch.setattr(warmup, "NUDGE_MAX_PER_RUN", 2)
    la = "America/Los_Angeles"
    for index in range(3):
        dialogue_for(
            w.flow,
            phone=f"+1555010009{index}",
            **in_zone(la, last_inbound_at=local(la, SEASONS["january"], 0, 30 + index)),
        )
    due = dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 9)))
    clock.moment = local(LONDON, SEASONS["january"], 19, 50)  # 11:50 in Los Angeles
    assert warmup.run_schedule()["nudged"] == 1
    assert [p["to"] for p in payloads(w.bot)] == [due.phone.lstrip("+")]


def test_browser_zone_beats_the_number(w, clock):
    """Two UK numbers silent since 09:00 Dubai (05:00 London): with the
    browser's Asia/Dubai the moment is 20:00 Dubai (16:00 UTC); by the number
    it is 20:00 London (20:00 UTC)."""
    dubai = ZoneInfo("Asia/Dubai")
    since = datetime(2026, 1, 14, 9, 0, tzinfo=dubai)
    browser = dialogue_for(w.flow, phone="+447400123456", **in_zone("Asia/Dubai", last_inbound_at=since))
    by_number = dialogue_for(w.flow, phone="+447400123457", payload=dict(SALALAH_VILLA), last_inbound_at=since)
    assert localtime.client_timezone(by_number.phone, by_number.lead.payload).key == LONDON
    assert localtime.client_timezone(browser.phone, browser.lead.payload).key == "Asia/Dubai"
    clock.moment = datetime(2026, 1, 14, 15, 50, tzinfo=dt_timezone.utc)
    assert warmup.run_schedule()["nudged"] == 1
    assert [p["to"] for p in payloads(w.bot)] == ["447400123456"]
    clock.moment = datetime(2026, 1, 14, 19, 50, tzinfo=dt_timezone.utc)
    assert warmup.run_schedule()["nudged"] == 1
    assert [p["to"] for p in payloads(w.bot)] == ["447400123456", "447400123457"]


def test_schedule_uses_the_flow_settings(w, clock):
    """Day 08-22 and 60 / 1380 min: silent since 23:00 -> 22:00 the next day."""
    WaqFlow.objects.filter(pk=w.flow.pk).update(
        warmup_nudge_day_from_hour=8, warmup_nudge_day_to_hour=22, warmup_nudge_after_min=60
    )
    dialogue_for(w.flow, **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 23)))
    clock.moment = local(LONDON, date(2026, 1, 15), 19, 50)
    assert warmup.run_schedule()["nudged"] == 0
    clock.moment = local(LONDON, date(2026, 1, 15), 21, 45)
    assert warmup.run_schedule()["nudged"] == 1


def test_schedule_query_count_does_not_grow_with_waiting_dialogues(w, clock, django_assert_max_num_queries):
    """Lead (payload) and flow come with the dialogue: waiting candidates
    cost no query each."""
    for index in range(6):
        dialogue_for(
            w.flow,
            phone=f"+4474001234{index:02d}",
            **in_zone(LONDON, last_inbound_at=local(LONDON, SEASONS["january"], 12, index)),
        )
    clock.moment = local(LONDON, SEASONS["january"], 19, 50)
    with django_assert_max_num_queries(3):
        assert warmup.run_schedule() == {"nudged": 0, "closed": 0}


# --------------------------------------------------------------- validation


@pytest.mark.django_db
def test_defaults_pass_the_flow_validation():
    flow = make_flow()
    assert (flow.warmup_nudge_after_min, flow.warmup_nudge_before_min) == (240, 1380)
    assert (flow.warmup_nudge_day_from_hour, flow.warmup_nudge_day_to_hour) == (10, 20)
    flow.full_clean()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "fields, field, words",
    [
        ({"warmup_nudge_day_from_hour": 20, "warmup_nudge_day_to_hour": 20}, "warmup_nudge_day_from_hour", "earlier"),
        ({"warmup_nudge_day_from_hour": 21, "warmup_nudge_day_to_hour": 20}, "warmup_nudge_day_from_hour", "earlier"),
        ({"warmup_nudge_day_to_hour": 25}, "warmup_nudge_day_to_hour", "24 or less"),
        # 10-20 is a 14 h night (+ 1 h for a clock change = 15 h): 14 h 59 min is too short.
        ({"warmup_nudge_after_min": 480, "warmup_nudge_before_min": 1379}, "warmup_nudge_before_min", "night"),
        # A window exactly as long as the night is no longer enough.
        ({"warmup_nudge_after_min": 240, "warmup_nudge_before_min": 1080}, "warmup_nudge_before_min", "night"),
        (
            # 12-18 is an 18 h night (+ 1 h), the window 360...1380 only 17 h.
            {"warmup_nudge_day_from_hour": 12, "warmup_nudge_day_to_hour": 18, "warmup_nudge_after_min": 360},
            "warmup_nudge_before_min",
            "night",
        ),
    ],
)
def test_flow_validation_refuses_bad_day_hours_and_short_windows(fields, field, words):
    flow = make_flow(**fields)
    with pytest.raises(ValidationError) as caught:
        flow.full_clean()
    assert field in caught.value.message_dict
    assert any(words in message for message in caught.value.message_dict[field])


@pytest.mark.django_db
def test_window_as_long_as_the_night_plus_an_hour_is_accepted():
    make_flow(warmup_nudge_after_min=0, warmup_nudge_before_min=900).full_clean()
    make_flow(campaign_id="90000000003", warmup_nudge_after_min=240, warmup_nudge_before_min=1140).full_clean()
    make_flow(
        campaign_id="90000000002", warmup_nudge_day_from_hour=0, warmup_nudge_day_to_hour=24,
        warmup_nudge_after_min=0, warmup_nudge_before_min=60,
    ).full_clean()
