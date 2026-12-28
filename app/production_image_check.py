"""D6.1: read-only production image-path preflight; never publish or cache."""
from __future__ import annotations

import argparse
import asyncio
import io
import ipaddress
import logging
import os
import re
import socket
import sys
from urllib.parse import urljoin, urlsplit

from app.production_moysklad import API, ROOT, MoyskladCheckError, get_json, uid, validate_token
from app.services.production_image_cache import original_extension

MODE = "ECZ_IMAGE_CHECK_MODE"
MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 25_000_000
MAX_THUMB = 65536
MAX_ITEMS = 10
STORE = "https://service.biznes-zakupki.ru/ecz-thumbnails/health"
HOST_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+")
FORBIDDEN = ("BOT_TOKEN", "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS",
             "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "ECZ_UPLOAD_TOKEN", "ECZ_BOT_TOKEN",
             "ECZ_BOT_ACTIVATION", "ECZ_WEB_ACTIVATION")


class ImageCheckError(MoyskladCheckError):
    """Only fixed messages, with no signed links, response bodies or tokens."""


def parse_hosts(raw):
    hosts = frozenset(h.strip().lower() for h in raw.split(",") if h.strip())
    if len(hosts) > 8 or any(not HOST_RE.fullmatch(h) or len(h) > 253
                             or h.endswith((".local", ".internal", ".localhost"))
                             or h.rsplit(".", 1)[-1].isdigit() for h in hosts):
        raise ImageCheckError("Некорректный список точных DNS-имён хранилища")
    return hosts


def validate_environment(action, limit, query, environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_PRODUCTION_MODE") != "runtime" or environ.get(MODE) != "read-only":
        raise ImageCheckError("Требуется изолированное production-окружение read-only")
    if any(environ.get(k) for k in FORBIDDEN):
        raise ImageCheckError("Проверке не нужны секреты Telegram и публикации")
    if type(limit) is not int or not 1 <= limit <= MAX_ITEMS:
        raise ImageCheckError("Размер выборки должен быть 1–10")
    if query is not None and (not 1 <= len(query.strip()) <= 80 or any(ord(c) < 32 for c in query)):
        raise ImageCheckError("Некорректный поисковый запрос")
    hosts = parse_hosts(environ.get("ECZ_IMAGE_STORAGE_HOSTS", ""))
    token = environ.get("MOYSKLAD_TOKEN")
    if action == "check":
        if token:
            raise ImageCheckError("Для офлайн-проверки передайте пустой токен МойСклад")
        return None, hosts
    if action != "preview":
        raise ImageCheckError("Неизвестный режим")
    return validate_token(token), hosts


def safe_url(raw):
    try:
        if not isinstance(raw, str) or len(raw) > 8192 or any(ord(c) <= 32 or ord(c) >= 127 for c in raw) or "\\" in raw:
            raise ValueError()
        p = urlsplit(raw)
        if (p.scheme != "https" or not p.hostname or p.username is not None or p.password is not None
                or p.port not in (443, None) or p.fragment or not HOST_RE.fullmatch(p.hostname)
                or p.hostname.rsplit(".", 1)[-1].isdigit()):
            raise ValueError()
        return p
    except ValueError as exc:
        raise ImageCheckError("Некорректная HTTPS-ссылка изображения") from exc


def api_download(raw):
    p = safe_url(raw)
    if p.hostname != "api.moysklad.ru" or not re.fullmatch(
            r"/api/remap/1\.2/download/[A-Za-z0-9_-]+", p.path):
        raise ImageCheckError("Не подтверждена ссылка API на оригинал")
    return raw


def collection_path(row, item):
    images = row.get("images")
    meta = images.get("meta") if isinstance(images, dict) else None
    if not isinstance(meta, dict):
        raise ImageCheckError("Отсутствие фото не подтверждено: нет метаданных images")
    size = meta.get("size")
    if size is not None and (type(size) is not int or not 0 <= size <= 10000):
        raise ImageCheckError("Некорректный размер коллекции изображений")
    p = safe_url(meta.get("href"))
    m = re.fullmatch(r"/api/remap/1\.2/entity/(product|variant|bundle)/([0-9a-f-]{36})/images", p.path)
    if p.hostname != "api.moysklad.ru" or p.query or not m or uid(m[2]) != item:
        raise ImageCheckError("Не подтверждена принадлежность коллекции товару")
    return p.path, size


async def first_image(api, item):
    item = uid(item)
    payload = await get_json(api, f"{ROOT}/entity/assortment", "Карточка товара",
                             params={"filter": f"id={item};archived=true;archived=false",
                                     "limit": 1, "groupBy": "consignment"})
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or uid(rows[0].get("id")) != item):
        raise ImageCheckError("Карточка товара не подтверждена")
    path, stated = collection_path(rows[0], item)
    payload = await get_json(api, path, "Коллекция изображений", params={"limit": 1, "offset": 0})
    rows = payload.get("rows") if isinstance(payload, dict) else None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    size = meta.get("size") if isinstance(meta, dict) else None
    if (type(size) is not int or not 0 <= size <= 10000 or not isinstance(rows, list)
            or len(rows) != min(size, 1) or (stated is not None and stated != size)):
        raise ImageCheckError("Не подтверждён размер коллекции изображений")
    if not rows:
        return None
    meta = rows[0].get("meta") if isinstance(rows[0], dict) else None
    return api_download(meta.get("downloadHref") if isinstance(meta, dict) else None)


async def public_dns(host):
    try:
        results = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not results or any(not ipaddress.ip_address(r[4][0]).is_global for r in results):
            raise ImageCheckError("Хранилище не имеет исключительно публичных DNS-адресов")
    except OSError as exc:
        raise ImageCheckError("Не удалось проверить DNS хранилища") from exc


async def download_image(client, initial, token, hosts, *, resolve=public_dns):
    url = api_download(initial)
    for _ in range(4):
        p = safe_url(url)
        host = p.hostname
        headers = {"Accept": "image/*", "Accept-Encoding": "identity"}
        if host == "api.moysklad.ru":
            api_download(url)
            # /download is mediated by the JSON API before returning media or a
            # redirect. Use the same negotiation as the established image client.
            headers = {"Authorization": f"Bearer {token}",
                       "Accept": "application/json;charset=utf-8",
                       "Accept-Encoding": "gzip"}
            stage = "Скачивание через API МойСклад"
        else:
            stage = "Скачивание из хранилища"
            if host not in hosts and not host.endswith(".moysklad.ru"):
                raise ImageCheckError(f"Требуется подтверждение DNS-имени хранилища: {host}")
            await resolve(host)
        async with client.stream("GET", url, headers=headers) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise ImageCheckError("Отсутствует адрес перенаправления")
                safe_url(location if "://" in location else urljoin(url, location))
                url = urljoin(url, location)
                continue
            if response.status_code != 200:
                raise ImageCheckError(f"{stage}: HTTP {response.status_code}")
            length = response.headers.get("content-length")
            if length is not None and (not length.isascii() or not length.isdecimal()
                                       or len(length) > 10 or int(length) > MAX_BYTES):
                raise ImageCheckError("Превышен лимит или неверный размер оригинала")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise ImageCheckError("Неожиданное кодирование оригинала")
            data = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(data) + len(chunk) > MAX_BYTES:
                    raise ImageCheckError("Превышен лимит оригинала")
                data.extend(chunk)
            if length is not None and len(data) != int(length):
                raise ImageCheckError("Неполный оригинал")
            return bytes(data)
    raise ImageCheckError("Превышен лимит перенаправлений")


def make_thumbnail(data):
    from PIL import Image, ImageOps
    ext = original_extension(data)
    if ext is None or len(data) > MAX_BYTES:
        raise ImageCheckError("Оригинал не является допустимым PNG/JPEG/WebP")
    try:
        with Image.open(io.BytesIO(data), formats=[{"png": "PNG", "jpg": "JPEG", "webp": "WEBP"}[ext]]) as source:
            if ext == "webp" and getattr(source, "n_frames", 1) != 1:
                raise ImageCheckError("Анимированный WebP не поддерживается для фото товара")
            if source.width * source.height > MAX_PIXELS:
                raise ImageCheckError("Превышен лимит пикселей оригинала")
            source.load()
            image = ImageOps.exif_transpose(source)
            image.thumbnail((160, 160))
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, "white")
            background.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            background.save(output, format="JPEG", quality=85)
            result = output.getvalue()
    except ImageCheckError:
        raise
    except Exception as exc:
        raise ImageCheckError("Оригинал не прошёл декодирование Pillow") from exc
    if not 0 < len(result) <= MAX_THUMB:
        raise ImageCheckError("Миниатюра не укладывается в лимит хранилища")
    return result


def synthetic_check():
    from PIL import Image
    for fmt in ("PNG", "JPEG", "WEBP"):
        try:
            fixture = io.BytesIO()
            if fmt == "JPEG":
                Image.new("RGB", (320, 200), "white").save(fixture, fmt)
            else:
                Image.new("RGBA", (320, 200), (0, 0, 0, 0)).save(fixture, fmt)
            result = make_thumbnail(fixture.getvalue())
            with Image.open(io.BytesIO(result)) as photo:
                photo.load()
                if photo.format != "JPEG" or photo.size != (160, 100) or photo.getpixel((0, 0)) != (255, 255, 255):
                    raise ImageCheckError("Не пройдена контрольная конвертация Pillow")
        except Exception as exc:
            raise ImageCheckError(f"Не пройдена контрольная конвертация {fmt} → JPEG") from exc


async def store_health(client):
    async with client.stream("GET", STORE) as response:
        if response.status_code != 204 or response.headers.get("X-ECZ-Thumbnail-Store") != "1":
            raise ImageCheckError(f"Хранилище миниатюр не подтверждено: HTTP {response.status_code}")


async def catalog_sample(engine, limit, query):
    from sqlalchemy import text
    from app.db.production_safety import assert_runtime_url
    from app.services.production_stock_baseline import check_schema
    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            await conn.run_sync(lambda c: check_schema(c, read_only=True))
            params = {"query": query.strip() if query else "", "limit": limit}
            predicate = "in_catalog AND is_working AND NOT archived AND strpos(lower(name), lower(:query)) > 0"
            count = await conn.scalar(text(f"SELECT count(*) FROM public.classification_products WHERE {predicate}"), params)
            rows = (await conn.execute(text(
                f"SELECT item_id FROM public.classification_products WHERE {predicate} ORDER BY name, item_id LIMIT :limit"
            ), params)).scalars().all()
    if not rows:
        raise ImageCheckError("В рабочем каталоге нет подходящих товаров")
    return count, tuple(uid(r) for r in rows)


async def probe(api, media, items, token, hosts, *, emit=print):
    await store_health(media)
    emit("[IMAGE CHECK] Хранилище: HTTPS 204, маркер подтверждён; право публикации не проверялось")
    photos = empty = failed = 0
    for i, item in enumerate(items, 1):
        try:
            async with asyncio.timeout(30):
                href = await first_image(api, item)
                if href is None:
                    empty += 1
                    emit(f"[IMAGE CHECK] {i}/{len(items)}: подтверждена пустая коллекция")
                else:
                    thumbnail = make_thumbnail(await download_image(media, href, token, hosts))
                    photos += 1
                    emit(f"[IMAGE CHECK] {i}/{len(items)}: оригинал декодирован, JPEG {len(thumbnail)} байт")
        except MoyskladCheckError as exc:
            failed += 1
            emit(f"[IMAGE CHECK] {i}/{len(items)}: {exc}")
        except Exception as exc:
            failed += 1
            emit(f"[IMAGE CHECK] {i}/{len(items)}: сбой ({type(exc).__name__})")
    emit(f"[IMAGE CHECK] Фото: {photos}; пустых коллекций: {empty}; ошибок: {failed}")
    if failed or not photos:
        raise ImageCheckError("Путь получения фото не подтверждён полностью; при необходимости выберите товар с фото")


async def run(action, limit, query):
    token, hosts = validate_environment(action, limit, query)
    from app.core.config import settings
    from app.db.database import engine
    try:
        if any(getattr(settings, k.lower(), None) for k in FORBIDDEN):
            raise ImageCheckError("В настройках обнаружены запрещённые секреты")
        if (settings.moysklad_token or None) != token:
            raise ImageCheckError("Токен настроек не совпадает с изолированным окружением")
        count, items = await catalog_sample(engine, limit, query)
        print(f"[IMAGE CHECK] Рабочий каталог: {count}; выборка: {len(items)}; схема и режим read-only подтверждены", flush=True)
        synthetic_check()
        print("[IMAGE CHECK] Pillow: контрольные PNG/JPEG/WebP → JPEG 160 px — OK", flush=True)
        if action == "preview":
            import httpx
            options = dict(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False, trust_env=False)
            async with httpx.AsyncClient(base_url=API, headers={"Authorization": f"Bearer {token}",
                                         "Accept": "application/json;charset=utf-8"}, **options) as api:
                async with httpx.AsyncClient(**options) as media:
                    async with asyncio.timeout(330):
                        await probe(api, media, items, token, hosts, emit=lambda line: print(line, flush=True))
        print("[IMAGE CHECK] OK: БД только чтение; публикация, клиентские операции и запись файлов не выполнялись", flush=True)
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "preview"])
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--query")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(args.action, args.limit, args.query))
    except MoyskladCheckError as exc:
        print(f"[IMAGE CHECK] ОШИБКА: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Never log unexpected exception text: URLs and credentials may be present.
        print(f"[IMAGE CHECK] ОШИБКА: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
