"""Telegram alerts for anomalies only (autostop, cap, send errors, quality,
template status, LLM unavailable). Never raises; no token or chat = log only.

Alert texts carry deal ids, never customer phone numbers or names. The flow
notifications (notify.py) may carry them and go through send_to_chat(), which
never logs the text and never falls back to the alert chat.
"""

import logging
import re

import requests
from django.conf import settings
from django.db import transaction

logger = logging.getLogger("django")

TELEGRAM_API = "https://api.telegram.org"
TIMEOUT_SECONDS = 10
MAX_TEXT = 3500


# separator.bitrix.crest.call_method: "Failed to call bitrix: <domain> status <code>, response: ..."
_CREST_STATUS = re.compile(r"^Failed to call bitrix: \S+ status (\d{3}),")


def error_brief(exc):
    """The exception type and, if known, the HTTP status - nothing else.

    The text of a failed Bitrix / Telegram call may carry the request itself
    (crest.call_method appends the data: a customer's question, name, number),
    so it is never logged or stored by the flow code.
    """
    status = None
    for candidate in (exc, getattr(exc, "__cause__", None)):
        code = getattr(getattr(candidate, "response", None), "status_code", None)
        if isinstance(code, int):
            status = code
            break
    if status is None:
        match = _CREST_STATUS.match(str(exc))
        status = int(match.group(1)) if match else None
    name = type(exc).__name__
    return f"{name} (HTTP {status})" if status else name


def send_alert(text):
    """Send now. Returns True only if Telegram accepted the message."""
    return _send(text, None, log_text=True)


def send_to_chat(text, chat_id=None, log_text=False):
    """A flow notification: to `chat_id` only - never to the alert chat (an
    empty chat_id = not sent, False).

    The text may carry a customer's name, number and question: it is never
    logged (log_text=False). Never raises; True only if Telegram accepted it.
    """
    if not (chat_id or "").strip():
        logger.warning("waq notification: no chat given, not sent")
        return False
    return _send(text, chat_id, log_text=log_text)


def _send(text, chat_id, log_text):
    shown = "(text withheld)"
    try:
        from .models import WaqSettings

        text = f"[waq] {text}"[:MAX_TEXT]
        if log_text:
            shown = text
        token = getattr(settings, "WAQ_TG_TOKEN", "") or ""
        chat_id = (chat_id or "").strip() or (WaqSettings.load().alert_chat_id or "").strip()
        if not token or not chat_id:
            logger.warning("waq alert (no telegram configured): %s", shown)
            return False
        response = requests.post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            timeout=TIMEOUT_SECONDS,
        )
        if response.status_code != 200:
            # The token is part of the URL; never log the request itself.
            logger.warning("waq alert: telegram answered %s", response.status_code)
            return False
        return True
    except Exception as exc:
        logger.warning("waq alert failed: %s: %s", type(exc).__name__, shown)
        return False


def alert_on_commit(text):
    """Send after the surrounding transaction commits (row locks are not held
    during the HTTP call); outside a transaction it is sent immediately."""
    try:
        transaction.on_commit(lambda: send_alert(text))
    except Exception as exc:
        logger.warning("waq alert could not be scheduled: %s", exc)
