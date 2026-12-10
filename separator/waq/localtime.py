"""The lead's local time, from the country code of the number."""

import functools
import logging
import zoneinfo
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


def local_hour(phone, now=None):
    now = now or timezone.now()
    return now.astimezone(lead_timezone(phone)).hour


def in_window(phone, start, end, now=None):
    return start <= local_hour(phone, now) < end


# For texts shown to the customer ({tz} of the warmup dialogue) the first zone
# of the number is not good enough: phonenumbers lists a country's zones in
# alphabetical order, so every UK mobile reads "Europe/Guernsey" and a Russian
# one "Asia/Almaty". lead_timezone() stays as it is (the reminder window).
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
