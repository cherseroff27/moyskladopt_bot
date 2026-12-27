"""Только GET: первое изображение ассортимента, ограниченный кеш в памяти процесса."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from uuid import UUID

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)
API_ROOT = "https://api.moysklad.ru"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_CACHE_BYTES = 16 * 1024 * 1024
MAX_CACHE_ITEMS = 64
IMAGE_TTL = 15 * 60
EMPTY_TTL = 5 * 60
ERROR_TTL = 30
LOAD_TIMEOUT = 8
JSON_ACCEPT = "application/json;charset=utf-8"


@dataclass(frozen=True)
class ProductImage:
    content: bytes
    filename: str


@dataclass(frozen=True)
class ImageSyncFetchError(Exception):
    """Безопасная диагностика загрузки; ссылки и токены не попадают в вывод."""
    kind: str
    stage: str
    host: str | None
    attempts: int
    status: int | None = None
    api_code: int | None = None


@dataclass
class _LoadProgress:
    stage: str = "prepare"
    host: str | None = None

    def start_request(self, url: str, stage: str) -> None:
        # Записываем до await: при ConnectTimeout HTTP-ответа ещё не будет.
        self.stage = stage
        self.host = urlsplit(url).hostname


_cache: OrderedDict[tuple[str, str], tuple[float, ProductImage | None]] = OrderedDict()


def _api_headers(token: str) -> dict[str, str]:
    # Даже /download сначала обрабатывается JSON API, который проверяет Accept.
    return {"Authorization": f"Bearer {token}", "Accept": JSON_ACCEPT, "Accept-Encoding": "gzip"}


async def _check_status(response: httpx.Response, stage: str) -> None:
    response.request.extensions["product_image_stage"] = stage
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError:
        # Сохраняем только числовой код API. Тело, URL и подписи хранилища не логируем.
        preview = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=4096):
            if len(preview) + len(chunk) > 8192:
                break
            preview.extend(chunk)
        else:
            try:
                code = json.loads(preview)["errors"][0]["code"]
                if type(code) is int:
                    response.extensions["product_image_error_code"] = code
            except (ValueError, KeyError, IndexError, TypeError):
                pass
        raise


def _cache_result(key: tuple[str, str], image: ProductImage | None, ttl: int) -> None:
    now = time.monotonic()
    for old_key, (expires, _) in list(_cache.items()):
        if expires <= now:
            del _cache[old_key]
    _cache[key] = (now + ttl, image)
    _cache.move_to_end(key)
    size = sum(len(value.content) for _, value in _cache.values() if value)
    while len(_cache) > MAX_CACHE_ITEMS or size > MAX_CACHE_BYTES:
        _, (_, old) = _cache.popitem(last=False)
        size -= len(old.content) if old else 0


def _https_url(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("Отсутствует ссылка на изображение")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.port not in (None, 443) or parts.fragment):
        raise ValueError("Некорректная ссылка на изображение")
    return value


def _download_url(image: dict) -> str:
    # Миниатюра не подменяет оригинал даже при временной ошибке скачивания.
    meta = image.get("meta") or {}
    value = _https_url(meta.get("downloadHref"))
    parts = urlsplit(value)
    if parts.hostname == "api.moysklad.ru" and parts.path.startswith("/api/remap/1.2/download/"):
        return value
    raise ValueError("Нет ссылки API на скачивание оригинала изображения")


async def _download(client: httpx.AsyncClient, url: str, token: str,
                    progress: _LoadProgress) -> ProductImage:
    for _ in range(4):
        url = _https_url(url)
        # МойСклад перенаправляет на временный URL хранилища. Токен остаётся только на API.
        is_api = urlsplit(url).hostname == "api.moysklad.ru"
        headers = _api_headers(token) if is_api else {"Accept": "image/*"}
        progress.start_request(url, "download_api" if is_api else "download_storage")
        async with client.stream("GET", url, headers=headers) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["location"])
                continue
            await _check_status(response, "download_api" if is_api else "download_storage")
            if int(response.headers.get("content-length", "0")) > MAX_IMAGE_BYTES:
                raise ValueError("Изображение слишком большое")
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                content.extend(chunk)
                if len(content) > MAX_IMAGE_BYTES:
                    raise ValueError("Изображение слишком большое")
            data = bytes(content)
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                extension = "png"
            elif data.startswith(b"\xff\xd8\xff"):
                extension = "jpg"
            else:
                raise ValueError("Ответ не является PNG/JPEG")
            return ProductImage(data, f"product.{extension}")
    raise ValueError("Слишком много перенаправлений изображения")


async def _image_rows(client: httpx.AsyncClient, item_id: str, token: str,
                  progress: _LoadProgress) -> list[dict]:
    url = f"{API_ROOT}/api/remap/1.2/entity/assortment"
    progress.start_request(url, "assortment")
    response = await client.get(
        url,
        params={"filter": f"id={item_id};archived=true;archived=false",
                "limit": 1, "groupBy": "consignment"},
        headers=_api_headers(token),
    )
    await _check_status(response, "assortment")
    rows = response.json()["rows"]
    if not isinstance(rows, list):
        raise ValueError("Некорректный ассортимент")
    if not rows:
        return []
    item = rows[0]
    if str(UUID(item["id"])) != item_id:
        raise ValueError("Ответ содержит другой товар")
    # Получаем коллекцию отдельным GET: не зависим от поддержки expand в ассортименте.
    meta = (item.get("images") or {}).get("meta")
    if not meta or meta.get("size") == 0:
        return []
    url = _https_url(meta.get("href"))
    parts = urlsplit(url)
    path = parts.path.strip("/").split("/")
    if (parts.hostname != "api.moysklad.ru" or parts.query or len(path) != 7
            or path[:4] != ["api", "remap", "1.2", "entity"]
            or path[4] not in {"product", "variant", "bundle"} or path[6] != "images"):
        raise ValueError("Некорректная ссылка на коллекцию изображений")
    UUID(path[5])
    progress.start_request(url, "images")
    response = await client.get(url, params={"limit": 1000, "offset": 0}, headers=_api_headers(token))
    await _check_status(response, "images")
    payload = response.json()
    image_rows = payload["rows"]
    if not isinstance(image_rows, list):
        raise ValueError("Некорректный список изображений")
    expected = (payload.get("meta") or {}).get("size")
    if expected is not None and (type(expected) is not int or expected < len(image_rows) or expected > 10000):
        raise ValueError("Некорректный размер коллекции изображений")
    while expected is not None and len(image_rows) < expected:
        if not image_rows:
            raise ValueError("Неполная коллекция изображений")
        progress.start_request(url, "images")
        response = await client.get(url, params={"limit": 1000, "offset": len(image_rows)},
                                    headers=_api_headers(token))
        await _check_status(response, "images")
        page = response.json()
        more = page.get("rows")
        if (not isinstance(more, list) or not more or len(image_rows) + len(more) > expected
                or (page.get("meta") or {}).get("size") != expected):
            raise ValueError("Коллекция изображений изменена во время чтения")
        image_rows.extend(more)
    return image_rows


async def _fetch(item_id: str, token: str, progress: _LoadProgress) -> ProductImage | None:
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        image_rows = await _image_rows(client, item_id, token, progress)
        if not image_rows:
            return None
        return await _download(client, _download_url(image_rows[0]), token, progress)


async def _fetch_gallery(item_id: str, token: str, progress: _LoadProgress) -> tuple[ProductImage, ...]:
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        image_rows = await _image_rows(client, item_id, token, progress)
        if len(image_rows) > 100:
            raise ValueError("У товара больше 100 изображений; нужен отдельный пакетный импорт")
        result: list[ProductImage] = []
        total = 0
        for row in image_rows:
            if not isinstance(row, dict):
                raise ValueError("Некорректная запись изображения")
            image = await _download(client, _download_url(row), token, progress)
            total += len(image.content)
            if total > 200 * 1024 * 1024:
                raise ValueError("Изображения товара превышают предел 200 МБ")
            result.append(image)
        return tuple(result)


async def get_product_image(item_id: str) -> ProductImage | None:
    item_id = str(UUID(item_id))
    token = settings.moysklad_token
    if not token:
        return None
    # При смене учётной записи прежние фото не используются.
    key = (hashlib.sha256(token.encode()).hexdigest(), item_id)
    cached = _cache.get(key)
    if cached and cached[0] > time.monotonic():
        _cache.move_to_end(key)
        return cached[1]
    # Отдельный объект на открытие карточки: параллельные запросы не смешивают этапы.
    progress = _LoadProgress()
    started = time.monotonic()
    try:
        async with asyncio.timeout(LOAD_TIMEOUT):
            image = await _fetch(item_id, token, progress)
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as exc:
        status, stage, code = None, None, None
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            stage = exc.request.extensions.get("product_image_stage")
            code = exc.response.extensions.get("product_image_error_code")
        logger.warning("Фото МойСклад недоступно: товар=%s; ошибка=%s; HTTP=%s; этап=%s; "
                       "сервер=%s; код_МС=%s; секунд=%.2f",
                       item_id, type(exc).__name__, status, stage or progress.stage,
                       progress.host, code, time.monotonic() - started)
        _cache_result(key, None, ERROR_TTL)
        return None
    _cache_result(key, image, IMAGE_TTL if image else EMPTY_TTL)
    return image


async def fetch_product_images_strict(item_id: str) -> tuple[ProductImage, ...]:
    """Все оригиналы; сетевые GET повторяются, повреждённые ответы не сохраняются."""
    item_id = str(UUID(item_id))
    token = settings.moysklad_token
    if not token:
        raise RuntimeError("Не указан MOYSKLAD_TOKEN")
    for attempt in range(1, 4):
        progress = _LoadProgress()
        try:
            async with asyncio.timeout(120):
                return await _fetch_gallery(item_id, token, progress)
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError) as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            code = exc.response.extensions.get("product_image_error_code") if status else None
            retryable = isinstance(exc, (httpx.TransportError, TimeoutError)) or status in {429, 500, 502, 503, 504}
            if retryable and attempt < 3:
                await asyncio.sleep(2 * attempt)
                continue
            raise ImageSyncFetchError(
                kind=type(exc).__name__, stage=progress.stage, host=progress.host,
                attempts=attempt, status=status, api_code=code if type(code) is int else None,
            ) from None
    raise AssertionError("Недостижимая ветвь повтора")
