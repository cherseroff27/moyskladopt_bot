"""Публичные версии миниатюр, без токенов Telegram/МойСклад в URL.

Этот модуль ничего не публикует: адрес настраивается владельцем при размещении.
"""
from urllib.parse import urlsplit
from uuid import UUID
import ipaddress
import io
import re

from app.core.config import settings
from app.services import production_image_reader
from app.integrations.product_image_store import image_digest, thumbnail_publication


def thumbnail_base(raw: str | None) -> str | None:
    if not raw or any(ch.isspace() for ch in raw) or "\\" in raw:
        return None
    try:
        url = urlsplit(raw)
        host = url.hostname
        if (url.scheme != "https" or not host or url.username or url.password
                or url.query or url.fragment or host == "localhost" or url.port not in (443, None)):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            if "." not in host or host.endswith(".local"):
                return None
        if not re.fullmatch(r"[A-Za-z0-9/_-]*", url.path) or "//" in url.path:
            return None
        return raw.rstrip("/")
    except ValueError:
        return None


def thumbnail_url(item_id: str) -> str | None:
    if production_image_reader.enabled():
        return production_image_reader.published_thumbnail_url(item_id)
    base = thumbnail_base(settings.product_thumbnail_base_url)
    if not base:
        return None
    digest = image_digest(item_id)
    if not digest:
        return None
    if settings.product_thumbnail_mode == "remote":
        if thumbnail_publication(item_id, base).get("digest") != digest:
            return None
    return f"{base}/{UUID(item_id)}/{digest}.jpg"


def resize_thumbnail(content: bytes) -> bytes:
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(content)) as source:
        if source.width * source.height > 25_000_000:
            raise ValueError("Изображение слишком большое")
        image = ImageOps.exif_transpose(source)
        image.thumbnail((160, 160))
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        output = io.BytesIO()
        background.save(output, format="JPEG", quality=85)
        return output.getvalue()
