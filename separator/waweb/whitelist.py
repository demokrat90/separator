"""The allowed customer numbers of a session (AllowedPhone), from Bitrix.

Every deal (all pipelines, all stages, closed ones too) whose ASSIGNED_BY_ID is
one of Session.allowed_responsible_ids, its contacts (crm.deal.contact.items.get:
the primary one and the others), their phones as digits.

Publishing (one transaction, the Session row locked): the table is replaced as a
whole, Session.allowed_version is bumped and allowed_refreshed_at set - only if
the session's scope (responsibles, app instance, line) and version are still
the ones the export started with. A confirmed empty answer IS applied (access
revoked = the list is emptied). Any doubt about the answer (an error, a
timeout, a page or batch command missing, a malformed "next") keeps the
previous list - but only for WAWEB_WHITELIST_MAX_AGE: after that the gate and
the workers treat the list as empty (allowed_map), and run_schedule sends one
Telegram alert per episode.

Changing the scope of a session clears its list at once (Session.save()).

Readers never pass a customer number into SQL: allowed_map() loads the whole
list of a session with one parameterless-by-number query and keeps it in
memory per process, keyed by Session.allowed_version.

The calls go through separator.bitrix.crest.call_method (as in waq) with the
session's app instance. Errors are logged by type and HTTP status only: crest
puts the request into its exception text.
"""

import logging
import threading

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .gate import digits

logger = logging.getLogger("django")

BITRIX_TIMEOUT_SECONDS = 10
BATCH_SIZE = 50
# Safety stop for a runaway pagination (50 deals a page).
MAX_DEAL_PAGES = 400

STALE_ALERT = "Белый список WhatsApp Артёма давно не обновлялся из Битрикса: сообщения в CRM не проходят"

# refresh() results
REFRESHED = "refreshed"
CLEARED = "cleared"
FAILED = "failed"
CHANGED = "changed"  # the session's scope changed during the export


class RefreshError(Exception):
    """Bitrix did not give a complete, usable answer: keep the previous list."""


def _brief(exc):
    from separator.waq import alerts

    return alerts.error_brief(exc)


def max_age_seconds():
    return int(getattr(settings, "WAWEB_WHITELIST_MAX_AGE", 24 * 3600))


# --------------------------------------------------------------- the snapshot

_cache = {}
_cache_lock = threading.Lock()


def clear_cache():
    with _cache_lock:
        _cache.clear()


def is_fresh(refreshed_at, now=None):
    if refreshed_at is None:
        return False
    now = now or timezone.now()
    return (now - refreshed_at).total_seconds() <= max_age_seconds()


def allowed_map(session_id, version, refreshed_at, now=None):
    """{phone digits: deal_id} of the session's current list. Empty if the
    list was never published or is older than WAWEB_WHITELIST_MAX_AGE. The
    query has no customer number in it; the result is kept in memory per
    (session, allowed_version)."""
    from .models import AllowedPhone

    if not is_fresh(refreshed_at, now):
        return {}
    with _cache_lock:
        cached = _cache.get(session_id)
        if cached is not None and cached[0] == version:
            return cached[1]
    rows = dict(AllowedPhone.objects.filter(session_id=session_id).values_list("phone", "deal_id"))
    with _cache_lock:
        _cache[session_id] = (version, rows)
    return rows


def session_allowed_map(session, now=None):
    return allowed_map(session.pk, session.allowed_version, session.allowed_refreshed_at, now)


# ------------------------------------------------------------------- Bitrix


def app_instance(session):
    """The Bitrix app instance of the session (its own, else its line's)."""
    if session.app_instance_id:
        return session.app_instance
    if session.line_id:
        from separator.bitrix import utils as bitrix_utils

        try:
            return bitrix_utils.get_line_app_instance(session.line, "waweb")
        except Exception as exc:
            logger.warning("waweb: no app instance for the session line (%s)", type(exc).__name__)
    return None


def _call(call_method, appinstance, method, params):
    answer = call_method(appinstance, method, params, timeout=BITRIX_TIMEOUT_SECONDS)
    if not isinstance(answer, dict) or "result" not in answer:
        raise RefreshError(f"{method}: no result")
    return answer


def _deals(call_method, appinstance, responsible_id):
    """{deal_id: primary contact id or None} of one responsible."""
    deals = {}
    start = 0
    for _page in range(MAX_DEAL_PAGES):
        answer = _call(
            call_method,
            appinstance,
            "crm.deal.list",
            {
                "filter": {"ASSIGNED_BY_ID": responsible_id},
                "select": ["ID", "CONTACT_ID"],
                "order": {"ID": "ASC"},
                "start": start,
            },
        )
        rows = answer["result"]
        if not isinstance(rows, list):
            raise RefreshError("crm.deal.list: result is not a list")
        for row in rows:
            deal_id = _int(row.get("ID")) if isinstance(row, dict) else None
            if not deal_id:
                raise RefreshError("crm.deal.list: a row without an id")
            deals[deal_id] = _int(row.get("CONTACT_ID"))
        if "next" not in answer:
            return deals
        next_start = answer["next"]
        # A "next" that is not a step forward is a broken answer, not the end.
        if isinstance(next_start, bool) or not isinstance(next_start, int) or next_start <= start:
            raise RefreshError("crm.deal.list: malformed next")
        start = next_start
    raise RefreshError("crm.deal.list: too many pages")


def _batch(call_method, appinstance, commands):
    """Run {key: "method?query"} in batches of 50. Returns ({key: result},
    {key: error}). Every command must come back as a result or an error,
    else RefreshError."""
    results, errors = {}, {}
    keys = list(commands)
    for start in range(0, len(keys), BATCH_SIZE):
        chunk_keys = keys[start : start + BATCH_SIZE]
        chunk = {key: commands[key] for key in chunk_keys}
        answer = _call(call_method, appinstance, "batch", {"halt": 0, "cmd": chunk})
        body = answer["result"]
        if not isinstance(body, dict):
            raise RefreshError("batch: result is not an object")
        # PHP sends an empty associative array as [].
        part = body.get("result")
        part_errors = body.get("result_error")
        part = {} if part in (None, []) else part
        part_errors = {} if part_errors in (None, []) else part_errors
        if not isinstance(part, dict) or not isinstance(part_errors, dict):
            raise RefreshError("batch: unexpected result shape")
        missing = [key for key in chunk_keys if key not in part and key not in part_errors]
        if missing:
            raise RefreshError(f"batch: {len(missing)} commands without an answer")
        results.update({key: part[key] for key in chunk_keys if key in part})
        errors.update({key: part_errors[key] for key in chunk_keys if key in part_errors and key not in part})
    return results, errors


def _not_found(error):
    if not isinstance(error, dict):
        return False
    code = str(error.get("error") or "").upper()
    description = str(error.get("error_description") or "").lower()
    return "NOT_FOUND" in code or "not found" in description


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def collect(call_method, appinstance, responsible_ids):
    """{phone digits: (contact_id, deal_id)} - the newest deal per number.
    Raises RefreshError / a crest exception on any Bitrix failure."""
    deals = {}
    for responsible_id in responsible_ids:
        deals.update(_deals(call_method, appinstance, responsible_id))
    if not deals:
        return {}

    # Contacts of every deal: the primary one and the others.
    deal_contacts = {deal_id: ({primary} if primary else set()) for deal_id, primary in deals.items()}
    items, errors = _batch(
        call_method,
        appinstance,
        {f"d{deal_id}": f"crm.deal.contact.items.get?id={deal_id}" for deal_id in deals},
    )
    for key, error in errors.items():
        if not _not_found(error):
            raise RefreshError("crm.deal.contact.items.get refused")
        # The deal is gone: none of its contacts count, not even the primary
        # one crm.deal.list gave a moment ago.
        deal_contacts.pop(_int(str(key)[1:]), None)
    for key, rows in items.items():
        deal_id = _int(str(key)[1:])
        if deal_id not in deal_contacts or not isinstance(rows, list):
            raise RefreshError("crm.deal.contact.items.get: unexpected answer")
        for row in rows:
            # A broken binding row is a broken export, not a row to skip.
            contact_id = _int(row.get("CONTACT_ID")) if isinstance(row, dict) else None
            if not contact_id:
                raise RefreshError("crm.deal.contact.items.get: a row without a contact")
            deal_contacts[deal_id].add(contact_id)

    contact_ids = sorted({contact_id for ids in deal_contacts.values() for contact_id in ids})
    if not contact_ids:
        return {}
    contacts, errors = _batch(
        call_method,
        appinstance,
        {f"c{contact_id}": f"crm.contact.get?id={contact_id}" for contact_id in contact_ids},
    )
    for key, error in errors.items():
        if not _not_found(error):
            raise RefreshError("crm.contact.get refused")
    phones_of = {}
    for key, contact in contacts.items():
        contact_id = _int(str(key)[1:])
        if not contact_id or not isinstance(contact, dict):
            raise RefreshError("crm.contact.get: unexpected answer")
        numbers = set()
        for entry in contact.get("PHONE") or []:
            value = digits(entry.get("VALUE") if isinstance(entry, dict) else "")
            if 7 <= len(value) <= 15:
                numbers.add(value)
        phones_of[contact_id] = numbers

    best = {}
    for deal_id in sorted(deal_contacts):  # ascending: the newest deal wins
        for contact_id in sorted(deal_contacts[deal_id]):
            for phone in phones_of.get(contact_id, ()):
                current = best.get(phone)
                if current is None or deal_id >= current[1]:
                    best[phone] = (contact_id, deal_id)
    return best


def _scope(session):
    return (*session.allowed_scope(), session.allowed_version)


def publish(session, found, scope=None, now=None):
    """Replace the session's list with `found` (may be empty) under a lock on
    the Session row. Returns REFRESHED / CLEARED, or CHANGED if the session's
    scope or version moved since `scope` was taken (nothing written)."""
    from .models import AllowedPhone, Session

    now = now or timezone.now()
    with transaction.atomic():
        locked = Session.objects.select_for_update().get(pk=session.pk)
        if scope is not None and _scope(locked) != scope:
            return CHANGED
        AllowedPhone.objects.filter(session=locked).delete()
        AllowedPhone.objects.bulk_create(
            [
                AllowedPhone(session=locked, phone=phone, contact_id=contact_id, deal_id=deal_id, refreshed_at=now)
                for phone, (contact_id, deal_id) in found.items()
            ]
        )
        # QuerySet.update(): no Session.save() hook, no scope check.
        Session.objects.filter(pk=locked.pk).update(
            allowed_refreshed_at=now,
            allowed_version=locked.allowed_version + 1,
            allowed_stale_alerted=False,
        )
    session.allowed_refreshed_at = now
    session.allowed_version = locked.allowed_version + 1
    session.allowed_stale_alerted = False
    return REFRESHED if found else CLEARED


def refresh(session, call_method=None):
    """Rebuild the session's list from Bitrix. Never raises. Returns one of
    REFRESHED / CLEARED / FAILED / CHANGED."""
    scope = _scope(session)
    try:
        responsible_ids = session.responsible_ids()
        if not responsible_ids:
            # Nobody is allowed: an empty list, confirmed.
            return publish(session, {}, scope)
        appinstance = app_instance(session)
        if appinstance is None:
            logger.error("waweb: allowed numbers not refreshed for session %s: no Bitrix app instance", session.pk)
            return FAILED
        if call_method is None:
            from separator.bitrix.crest import call_method
        found = collect(call_method, appinstance, responsible_ids)
    except Exception as exc:
        logger.error("waweb: allowed numbers not refreshed for session %s: %s", session.pk, _brief(exc))
        return FAILED

    try:
        result = publish(session, found, scope)
    except Exception as exc:
        logger.error("waweb: allowed numbers not saved for session %s: %s", session.pk, type(exc).__name__)
        return FAILED
    if result == CHANGED:
        logger.warning("waweb: session %s changed during the refresh; the result is dropped", session.pk)
    else:
        logger.info("waweb: session %s allows %s numbers", session.pk, len(found))
    return result


def alert_if_stale(session, now=None):
    """One Telegram alert per episode of a list older than the max age (the
    gate lets nothing through meanwhile). Returns True if an alert was sent."""
    from .models import Session

    if session.filter_mode == Session.FILTER_OFF or session.allowed_stale_alerted:
        return False
    if is_fresh(session.allowed_refreshed_at, now):
        return False
    try:
        from separator.waq import alerts

        chat_id = (session.alert_chat_id or "").strip()
        sent = alerts.send_to_chat(STALE_ALERT, chat_id) if chat_id else alerts.send_alert(STALE_ALERT)
    except Exception as exc:
        logger.warning("waweb: stale list alert failed (%s)", type(exc).__name__)
        return False
    if sent:
        Session.objects.filter(pk=session.pk).update(allowed_stale_alerted=True)
        session.allowed_stale_alerted = True
    return bool(sent)
