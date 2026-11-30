"""The allowed customer numbers of a session (AllowedPhone), from Bitrix.

Every deal (all pipelines, all stages, closed ones too) whose ASSIGNED_BY_ID is
one of Session.allowed_responsible_ids, its contacts (crm.deal.contact.items.get:
the primary one and the others), their phones as digits. The table is replaced
as a whole in one transaction, so the gate sees either the old or the new list.

A failing Bitrix (error, timeout, an answer of an unexpected shape) leaves the
previous list untouched and never raises. An empty result while the previous
list was not empty is not applied either: a sudden empty answer is more likely
a permission problem than every deal being reassigned at once.

The calls go through separator.bitrix.crest.call_method (as in waq) with the
session's app instance. Errors are logged by type and HTTP status only: crest
puts the request into its exception text.
"""

import logging

from django.db import transaction
from django.utils import timezone

from .gate import digits

logger = logging.getLogger("django")

BITRIX_TIMEOUT_SECONDS = 10
BATCH_SIZE = 50
# Safety stop for a runaway pagination (50 deals a page).
MAX_DEAL_PAGES = 400

# refresh() results
REFRESHED = "refreshed"
SKIPPED = "skipped"
FAILED = "failed"
KEPT = "kept"


class RefreshError(Exception):
    """Bitrix did not give a usable answer: keep the previous list."""


def _brief(exc):
    from separator.waq import alerts

    return alerts.error_brief(exc)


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
            if deal_id:
                deals[deal_id] = _int(row.get("CONTACT_ID"))
        next_start = answer.get("next")
        if not isinstance(next_start, int) or next_start <= start:
            return deals
        start = next_start
    raise RefreshError("crm.deal.list: too many pages")


def _batch(call_method, appinstance, commands):
    """Run {key: "method?query"} in batches of 50. Returns ({key: result},
    {key: error}); raises RefreshError if the batch answer is malformed."""
    results, errors = {}, {}
    keys = list(commands)
    for start in range(0, len(keys), BATCH_SIZE):
        chunk = {key: commands[key] for key in keys[start : start + BATCH_SIZE]}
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
        results.update(part)
        errors.update(part_errors)
    return results, errors


def _not_found(error):
    if not isinstance(error, dict):
        return False
    code = str(error.get("error") or "").upper()
    description = str(error.get("error_description") or "").lower()
    return "NOT_FOUND" in code or "not found" in description


def _int(value):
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
    for key, rows in items.items():
        deal_id = _int(str(key)[1:])
        if deal_id not in deal_contacts or not isinstance(rows, list):
            continue
        for row in rows:
            contact_id = _int(row.get("CONTACT_ID")) if isinstance(row, dict) else None
            if contact_id:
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
            continue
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


def refresh(session, call_method=None):
    """Replace the session's AllowedPhone rows from Bitrix. Never raises.
    Returns one of REFRESHED / SKIPPED / FAILED / KEPT."""
    from .models import AllowedPhone

    try:
        responsible_ids = session.responsible_ids()
        if not responsible_ids:
            return SKIPPED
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
        now = timezone.now()
        with transaction.atomic():
            existing = AllowedPhone.objects.select_for_update().filter(session=session)
            if not found and existing.exists():
                logger.warning(
                    "waweb: Bitrix gave no numbers for session %s; the previous list is kept", session.pk
                )
                return KEPT
            existing.delete()
            AllowedPhone.objects.bulk_create(
                [
                    AllowedPhone(session=session, phone=phone, contact_id=contact_id, deal_id=deal_id, refreshed_at=now)
                    for phone, (contact_id, deal_id) in found.items()
                ]
            )
            session.allowed_refreshed_at = now
            session.save(update_fields=["allowed_refreshed_at"])
        logger.info("waweb: session %s allows %s numbers", session.pk, len(found))
        return REFRESHED
    except Exception as exc:
        logger.error("waweb: allowed numbers not saved for session %s: %s", session.pk, type(exc).__name__)
        return FAILED
