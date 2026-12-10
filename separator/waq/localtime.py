"""The lead's local time, from the country code of the number."""

import functools
import logging
import zoneinfo
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.utils import timezone

logger = logging.getLogger("django")

DEFAULT_TZ = "Asia/Dubai"


def lead_timezone(phone):
    """First time zone of the number's country/region; Asia/Dubai if unknown."""
    try:
        import phonenumbers
        from phonenumbers import timezone as pn_timezone

        zones = pn_timezone.time_zones_for_number(phonenumbers.parse(phone, None))
        for zone in zones or ():
            if zone and zone != "Etc/Unknown":
                return ZoneInfo(zone)
    except Exception as exc:  # unparseable number, or phonenumbers without tz data
        logger.info("waq: no time zone for a lead number (%s), using %s", type(exc).__name__, DEFAULT_TZ)
    return ZoneInfo(DEFAULT_TZ)


def local_hour(phone, now=None, payload=None):
    """The lead's local hour: by the browser zone (client_timezone of the
    payload) if it is usable, else by the number (lead_timezone)."""
    now = now or timezone.now()
    zone = browser_timezone(payload.get(CLIENT_TIMEZONE_KEY)) if isinstance(payload, dict) else None
    return now.astimezone(zone or lead_timezone(phone)).hour


def in_window(phone, start, end, now=None, payload=None):
    return start <= local_hour(phone, now, payload) < end


# For texts shown to the customer ({tz} of the warmup dialogue) the first zone
# of the number is not good enough: phonenumbers lists a country's zones in
# alphabetical order, so every UK mobile reads "Europe/Guernsey" and a Russian
# one "Asia/Almaty". lead_timezone() stays as it is: the reminder window uses
# the browser's zone (client_timezone) when there is a usable one, and this
# first-zone-of-the-number rule as before when there is not.
# Where a number maps to several zones, the main zone of the country is taken
# if it is among them; old IANA names are shown by their current name.
MAIN_ZONES = ("Europe/London", "Europe/Moscow", "Australia/Sydney")
ZONE_ALIASES = {"Asia/Calcutta": "Asia/Kolkata", "Asia/Saigon": "Asia/Ho_Chi_Minh", "Asia/Katmandu": "Asia/Kathmandu"}


def _number_display_zone(phone):
    """display_timezone() by the number only: ZoneInfo, or None if unknown."""
    try:
        import phonenumbers
        from phonenumbers import timezone as pn_timezone

        zones = [z for z in pn_timezone.time_zones_for_number(phonenumbers.parse(phone, None)) or () if z]
        zones = [z for z in zones if z != "Etc/Unknown"]
        if zones:
            main = next((z for z in MAIN_ZONES if z in zones), zones[0])
            return ZoneInfo(ZONE_ALIASES.get(main, main))
    except Exception as exc:
        logger.info("waq: no time zone for a lead number (%s), using %s", type(exc).__name__, DEFAULT_TZ)
    return None


def display_timezone(phone):
    """The zone to name to the customer (and to people): ZoneInfo."""
    return _number_display_zone(phone) or ZoneInfo(DEFAULT_TZ)


# The customer's zone in the warmup dialogue. The site may send the browser's
# zone (IANA name) as the lead's top-level "client_timezone" (kept in
# lead.payload, checked here when read): it beats the number's country (a
# Russian number living in Dubai gets Dubai time). Order of the sources:
# 1. client_timezone, if usable; 2. the number (display_timezone's rule);
# 3. Asia/Dubai. Not usable (ignored silently): not a string, blank, not a
# known zone, or a "blank" zone that private browsers and bots report.
CLIENT_TIMEZONE_KEY = "client_timezone"
CLIENT_TIMEZONE_MAX = 64
BLANK_ZONES = frozenset(
    z.casefold() for z in ("UTC", "UCT", "GMT", "GMT0", "GMT+0", "GMT-0", "Universal", "Zulu", "Greenwich")
)
SOURCE_BROWSER = "browser"
SOURCE_PHONE = "phone"
SOURCE_DEFAULT = "default"
# Old IANA names a browser may still report -> the current name (also for {tz}).
BROWSER_ZONE_ALIASES = {**ZONE_ALIASES, "Europe/Kiev": "Europe/Kyiv"}


@functools.lru_cache(maxsize=1)
def _known_zones():
    """{casefolded name: IANA name} of the zones of this system / tzdata."""
    try:
        return {zone.casefold(): zone for zone in zoneinfo.available_timezones()}
    except Exception:
        return {}


def browser_timezone(value):
    """ZoneInfo of a usable client_timezone value, else None (never raises).
    The name is matched case-insensitively against the known zones, so the
    result does not depend on the file system (macOS opens "europe/london")."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > CLIENT_TIMEZONE_MAX:
        return None
    known = _known_zones()
    if known:
        name = known.get(text.casefold())
        if name is None:
            return None
    else:  # no zone list (no tz data): the name as it is
        name = text
    if name.casefold() in BLANK_ZONES or name.casefold().startswith("etc/"):
        return None
    for candidate in (BROWSER_ZONE_ALIASES.get(name, name), name):
        try:
            return ZoneInfo(candidate)
        except Exception:  # an old tz data set without the current name
            continue
    return None


def client_timezone_with_source(phone, payload=None):
    """(ZoneInfo, source) of the customer: source "browser" (client_timezone
    of the lead's payload), "phone" (the number's country) or "default"."""
    raw = payload.get(CLIENT_TIMEZONE_KEY) if isinstance(payload, dict) else None
    zone = browser_timezone(raw)
    if zone is not None:
        return zone, SOURCE_BROWSER
    zone = _number_display_zone(phone)
    if zone is not None:
        return zone, SOURCE_PHONE
    return ZoneInfo(DEFAULT_TZ), SOURCE_DEFAULT


def client_timezone(phone, payload=None):
    """The customer's zone for the warmup dialogue: ZoneInfo (see above)."""
    return client_timezone_with_source(phone, payload)[0]


# ------------------------------------------------------------- daytime nudge
# The customer's daytime: local hour day_from <= h < day_to (0 <= from < to <=
# 24), as the closed interval of instants [from:00, to:00] of each local date:
# the very end of the day (to:00) counts as daytime, so the latest daytime
# moment exists. Wall clock times are turned into instants through ZoneInfo
# (fold 0): a to:00 that a clock change skips is the instant of the change
# itself, so a day never ends later than its last local minute.


def wall_instant(day, hour, zone):
    """The UTC instant of `hour`:00 local (0..24; 24 = midnight of the next
    day) on the local date `day` in `zone`."""
    if hour >= 24:
        day, hour = day + timedelta(days=1), hour - 24
    return datetime(day.year, day.month, day.day, hour, tzinfo=zone).astimezone(dt_timezone.utc)


def is_daytime(moment, zone, day_from, day_to):
    """True if the aware `moment` is daytime in `zone`: from:00 <= local <= to:00."""
    local_day = moment.astimezone(zone).date()
    for day in (local_day - timedelta(days=1), local_day):
        if wall_instant(day, day_from, zone) <= moment <= wall_instant(day, day_to, zone):
            return True
    return False


def _day_segment_start(moment, zone, day_from, day_to):
    """(start, day) of the daytime stretch [from:00, to:00] that holds the aware
    `moment`: the instant of its from:00 and the local date `day` it belongs to;
    None if `moment` is night. When two stretches touch, the later one."""
    local_day = moment.astimezone(zone).date()
    for day in (local_day, local_day - timedelta(days=1)):
        start = wall_instant(day, day_from, zone)
        if start <= moment <= wall_instant(day, day_to, zone):
            return start, day
    return None


def nudge_target(last_inbound_at, zone, after_min, before_min, day_from, day_to, min_stretch=timedelta(0)):
    """The latest daytime moment of [last_inbound_at + after_min,
    last_inbound_at + before_min] (aware UTC datetime), or None if the whole
    window is night (WaqFlow.clean makes the window at least as long as a
    night; a clock change can still make one night longer).

    latest itself if it is daytime, else the end of the day (to:00 local)
    that comes last before it - if that is not earlier than earliest.
    min_stretch: if latest is daytime but less than min_stretch after the
    start of its day (the schedule could miss such a short stretch), the end
    of the previous day is taken instead, if it is not earlier than earliest."""
    earliest = last_inbound_at + timedelta(minutes=after_min)
    latest = (last_inbound_at + timedelta(minutes=before_min)).astimezone(dt_timezone.utc)
    if is_daytime(latest, zone, day_from, day_to):
        segment = _day_segment_start(latest, zone, day_from, day_to)
        if segment is not None and latest - segment[0] < min_stretch:
            start, day = segment
            previous_end = wall_instant(day - timedelta(days=1), day_to, zone)
            if previous_end < start and previous_end >= earliest:
                return previous_end
        return latest
    local_day = latest.astimezone(zone).date()
    end = None
    for day in (local_day, local_day - timedelta(days=1)):
        candidate = wall_instant(day, day_to, zone)
        if candidate <= latest:
            end = candidate
            break
    if end is None or end < earliest:
        return None
    return end
