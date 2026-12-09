"""Images for the warmup dialogue as Graph media ids.

Meta accepts only JPEG / PNG for an `image` message (and an image header),
while the site serves webp: the image is downloaded (10 s, at most 5 MB),
converted to JPEG with Pillow, uploaded to POST /{phone_id}/media once, and
its media id kept for 25 days (Meta keeps uploads for 30). Any failure returns
None: the caller sends the message without the image.

Called only from the waq worker (warmup.py), never from a webhook hook and
never under a row lock.
"""

import io
import logging
from datetime import timedelta

import requests
from django.utils import timezone

from . import alerts

logger = logging.getLogger("django")

DOWNLOAD_TIMEOUT_SECONDS = 10
MAX_BYTES = 5 * 1024 * 1024
CACHE_DAYS = 25
JPEG_QUALITY = 88


def download(url):
    """The image bytes, or None (timeout, error status, over MAX_BYTES)."""
    try:
        with requests.get(url, timeout=DOWNLOAD_TIMEOUT_SECONDS, stream=True) as response:
            if response.status_code != 200:
                logger.warning("waq: image download answered %s", response.status_code)
                return None
            chunks = []
            size = 0
            for chunk in response.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    logger.warning("waq: image over %s bytes, not used", MAX_BYTES)
                    return None
                chunks.append(chunk)
            return b"".join(chunks)
    except Exception as exc:
        logger.warning("waq: image download failed: %s", alerts.error_brief(exc))
        return None


def to_jpeg(data):
    """JPEG bytes of any image Pillow reads (transparency on white), or None."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.mode in ("RGBA", "LA", "P"):
                rgba = image.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                image = background
            elif image.mode != "RGB":
                image = image.convert("RGB")
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True)
            return out.getvalue()
    except Exception as exc:
        logger.warning("waq: image conversion failed: %s", type(exc).__name__)
        return None


def upload(phone, jpeg, filename):
    """POST /{phone_id}/media; the media id or None."""
    from separator.waba import utils as waba_utils

    try:
        result = waba_utils.call_api(
            waba=phone.waba,
            endpoint=f"{phone.phone_id}/media",
            method="post",
            files={"file": (filename, jpeg, "image/jpeg")},
            data={"messaging_product": "whatsapp", "type": "image/jpeg"},
        )
    except Exception as exc:
        logger.warning("waq: media upload failed: %s", alerts.error_brief(exc))
        return None
    media_id = result.get("id") if isinstance(result, dict) else None
    return str(media_id) if media_id else None


def jpeg_media_id(phone, url):
    """Cached or fresh media id of the image at `url` as JPEG, or None."""
    from .models import WaqMediaCache

    if phone is None or not phone.phone_id or not url:
        return None
    fresh_since = timezone.now() - timedelta(days=CACHE_DAYS)
    cached = WaqMediaCache.objects.filter(phone_id=phone.phone_id, url=url[:500], uploaded_at__gte=fresh_since).first()
    if cached is not None:
        return cached.media_id
    data = download(url)
    if data is None:
        return None
    jpeg = to_jpeg(data)
    if jpeg is None:
        return None
    name = (url.rsplit("/", 1)[-1].rsplit(".", 1)[0] or "image")[:80] + ".jpg"
    media_id = upload(phone, jpeg, name)
    if media_id is None:
        return None
    WaqMediaCache.objects.update_or_create(
        phone_id=phone.phone_id, url=url[:500], defaults={"media_id": media_id, "uploaded_at": timezone.now()}
    )
    return media_id
