"""The lead's local time, from the country code of the number."""

import logging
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


def display_timezone(phone):
    """The zone to name to the customer (and to people): ZoneInfo."""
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
    return ZoneInfo(DEFAULT_TZ)
