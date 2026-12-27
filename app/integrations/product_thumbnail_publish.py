"""Доставка малых JPEG на выделенный HTTPS-сервис; оригиналы не передаются."""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from uuid import UUID

import httpx

from app.core.config import settings
from app.integrations.product_image_store import (
    image_digest, known_empty, read_image, thumbnail_publication, save_thumbnail_publication,
)
from app.integrations.product_thumbnails import resize_thumbnail, thumbnail_base

# Повторное подтверждение защищает от утраты серверного тома или его восстановления.
REPUBLISH_SECONDS = 7 * 86400
RETRY_SECONDS = 1800


def remote_configuration() -> tuple[str, str] | None:
    if settings.product_thumbnail_mode != "remote":
        return None
    base = thumbnail_base(settings.product_thumbnail_base_url)
    secret = settings.product_thumbnail_upload_token
    token = secret.get_secret_value() if secret else ""
    if not base or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Для remote нужны HTTPS PRODUCT_THUMBNAIL_BASE_URL и отдельный PRODUCT_THUMBNAIL_UPLOAD_TOKEN")
    try:
        import PIL  # noqa: F401
    except ImportError:
        raise ValueError("Установите зависимости из requirements-thumbnails.txt") from None
    return base, token


def publish_needed(item_id: str, base: str, *, now: float | None = None) -> bool:
    current = time.time() if now is None else now
    record = thumbnail_publication(item_id, base)
    if current < record.get("retry_at", 0):
        return False
    digest = image_digest(item_id)
    if digest:
        return (record.get("digest") != digest
                or current - record.get("published_at", 0) >= REPUBLISH_SECONDS)
    # Отсутствие локального файла или сетевой сбой не означают, что фото удалили.
    return known_empty(item_id) and bool(record.get("digest"))


async def publish_one(item_id: str, base: str, token: str,
                      client: httpx.AsyncClient) -> bool:
    """Запись подтверждения только после HTTP 204; при ошибке остаётся прежняя версия."""
    item_id = str(UUID(item_id))
    digest = image_digest(item_id)
    headers = {"Authorization": f"Bearer {token}"}
    if digest:
        image = await asyncio.to_thread(read_image, item_id)
        if image is None or hashlib.sha256(image.content).hexdigest() != digest:
            raise ValueError("Оригинал отсутствует или изменился во время чтения")
        content = await asyncio.to_thread(resize_thumbnail, image.content)
        response = await client.put(f"{base}/{item_id}/{digest}.jpg", content=content,
                                    headers={**headers, "Content-Type": "image/jpeg"})
    elif known_empty(item_id):
        response = await client.delete(f"{base}/{item_id}", headers=headers)
    else:
        return False
    # Не принимаем HTML страниц прокси, редиректы и прочие ответы за публикацию.
    if response.status_code != 204 or response.headers.get("X-ECZ-Thumbnail-Store") != "1":
        raise RuntimeError(f"Хранилище миниатюр: HTTP {response.status_code}")
    save_thumbnail_publication(item_id, base, {"digest": digest, "published_at": time.time()})
    return True


async def publish_pending(ids: tuple[str, ...], limit: int, config: tuple[str, str]) -> dict[str, int]:
    base, token = config
    pending = [item_id for item_id in ids if publish_needed(item_id, base)]
    # Сначала невыложенные/изменённые, затем плановое повторное подтверждение.
    pending.sort(key=lambda i: (thumbnail_publication(i, base).get("digest") == image_digest(i),
                                thumbnail_publication(i, base).get("published_at", 0)))
    counts = {"published": 0, "publish_errors": 0}
    print(f"[THUMBNAILS] Ожидают публикации: {len(pending)}; лимит: {limit}", flush=True)
    async with httpx.AsyncClient(timeout=httpx.Timeout(12, connect=5), follow_redirects=False) as client:
        for i in pending[:limit]:
            try:
                if await publish_one(i, base, token, client):
                    counts["published"] += 1
            except (OSError, ValueError, RuntimeError, httpx.HTTPError) as exc:
                record = thumbnail_publication(i, base)
                record["retry_at"] = time.time() + RETRY_SECONDS
                save_thumbnail_publication(i, base, record)
                counts["publish_errors"] += 1
                # RuntimeError здесь содержит только HTTP-код; никогда не выводим URL/токен.
                reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
                print(f"[THUMBNAILS] Товар={i}; ошибка={reason}; повтор позже", flush=True)
                # При сетевой/серверной аварии не задерживаем десятки запросов подряд.
                if isinstance(exc, (httpx.HTTPError, RuntimeError)):
                    break
    return counts
