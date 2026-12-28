"""D6.2: production gallery cache and thumbnail publication, no Telegram/DB writes."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import logging
import os
import re
import signal
import sys
import tempfile
import time

from app import production_image_check as source
from app.production_moysklad import API, ROOT as API_ROOT, get_json, uid, validate_token, MoyskladCheckError
from app.services.production_image_cache import (
    Cache, CacheError, QuotaError, ROOT, MARKER, MARKER_VALUE, MAX_GALLERY,
    MAX_GALLERY_BYTES, first_digest, writer_lock,
)

MODE = "ECZ_IMAGE_WORKER_MODE"
ACTIVATION = "ECZ_IMAGE_WORKER_ACTIVATION"
PERMIT = "sync-product-images"
UPLOAD = "ECZ_IMAGE_UPLOAD_TOKEN"
BASE = source.STORE.removesuffix("/health")
REFRESH = 86400
REPUBLISH = 7 * 86400
RETRY = 1800
PUBLISH_RETRY = 300
MAX_CATALOG = 30000


class WorkerError(RuntimeError):
    """Fixed diagnostics; never include arbitrary exception text."""


def validate_environment(action, confirmation=None, limit=40, interval=3, query=None, environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_PRODUCTION_MODE") != "runtime" or environ.get(MODE) != "images-only":
        raise WorkerError("Требуется изолированное production-окружение images-only")
    if any(environ.get(k) for k in source.FORBIDDEN):
        raise WorkerError("Секреты Telegram, кабинета и старого uploader запрещены")
    if type(limit) is not int or not 1 <= limit <= 100 or type(interval) is not int or not 2 <= interval <= 60:
        raise WorkerError("Лимит 1–100; интервал 2–60 минут")
    if query is not None and (action != "once" or not 1 <= len(query.strip()) <= 80 or any(ord(c) < 32 for c in query)):
        raise WorkerError("Поиск 1–80 символов разрешён только с once")
    raw_quota = environ.get("ECZ_IMAGE_CACHE_MIB", "8192")
    if not re.fullmatch(r"[0-9]{1,5}", raw_quota) or not 256 <= int(raw_quota) <= 16384:
        raise WorkerError("Лимит кэша 256–16384 MiB")
    quota = int(raw_quota) * 1024**2
    hosts = source.parse_hosts(environ.get("ECZ_IMAGE_STORAGE_HOSTS", ""))
    token = environ.get("MOYSKLAD_TOKEN")
    secret = environ.get(UPLOAD)
    if action in ("once", "loop"):
        if confirmation != PERMIT or environ.get(ACTIVATION) != PERMIT:
            raise WorkerError("Запись и публикация требуют активации и явного подтверждения")
        token = validate_token(token)
        if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret) or secret == token:
            raise WorkerError("Требуется отдельный токен публикации миниатюр")
        return token, secret, hosts, quota
    if action not in ("check", "rehearse") or confirmation is not None or token or secret:
        raise WorkerError("Для офлайн-проверки токены и активация не требуются; передайте пустые токены")
    return None, None, hosts, quota


def verify_volume(root):
    marker = root / MARKER
    if root.is_symlink() or marker.is_symlink() or not marker.is_file() or marker.stat().st_size != len(MARKER_VALUE):
        raise WorkerError("Не подтверждён отдельный том фотографий")
    if marker.read_text(encoding="ascii") != MARKER_VALUE or not os.access(root, os.W_OK):
        raise WorkerError("Том фотографий недоступен для UID image-worker")


async def catalog(engine, query=None):
    from sqlalchemy import text
    from app.db.production_safety import assert_runtime_url
    from app.services.production_stock_baseline import check_schema
    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            await conn.run_sync(lambda c: check_schema(c, read_only=True))
            rows = (await conn.execute(text(
                "SELECT item_id FROM public.classification_products "
                "WHERE in_catalog AND is_working AND NOT archived "
                "AND strpos(lower(name), lower(:query)) > 0 ORDER BY item_id LIMIT :limit"
            ), {"query": query.strip() if query else "", "limit": MAX_CATALOG + 1})).scalars().all()
    if not rows or len(rows) > MAX_CATALOG:
        raise WorkerError("Пустая или превышающая лимит выборка рабочего каталога")
    items = tuple(uid(row) for row in rows)
    if len(set(items)) != len(items):
        raise WorkerError("Повтор идентификатора в рабочем каталоге")
    return items


async def gallery_links(api, item):
    item = uid(item)
    payload = await get_json(api, f"{API_ROOT}/entity/assortment", "Карточка товара",
                             params={"filter": f"id={item};archived=true;archived=false",
                                     "limit": 1, "groupBy": "consignment"})
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or uid(rows[0].get("id")) != item):
        raise WorkerError("Карточка товара не подтверждена")
    path, stated = source.collection_path(rows[0], item)
    if stated is not None and stated > MAX_GALLERY:
        raise WorkerError("Галерея превышает лимит; не обрезается")
    payload = await get_json(api, path, "Коллекция изображений", params={"limit": MAX_GALLERY, "offset": 0})
    rows = payload.get("rows") if isinstance(payload, dict) else None
    meta = payload.get("meta") if isinstance(payload, dict) else None
    size = meta.get("size") if isinstance(meta, dict) else None
    if (type(size) is not int or not 0 <= size <= MAX_GALLERY or not isinstance(rows, list)
            or len(rows) != size or (stated is not None and stated != size)):
        raise WorkerError("Галерея неполная или изменилась во время чтения")
    links = []
    for row in rows:
        meta = row.get("meta") if isinstance(row, dict) else None
        links.append(source.api_download(meta.get("downloadHref") if isinstance(meta, dict) else None))
    if len(set(links)) != len(links):
        raise WorkerError("Повтор ссылки в галерее")
    return tuple(links)


async def fetch_gallery(api, media, item, token, hosts):
    originals = []
    total = 0
    links = await gallery_links(api, item)
    for link in links:
        data = await source.download_image(media, link, token, hosts)
        total += len(data)
        if total > MAX_GALLERY_BYTES:
            raise WorkerError("Превышен общий размер галереи; не обрезается")
        source.make_thumbnail(data)  # Fully decode every original before commit.
        originals.append(data)
        await asyncio.sleep(.2)
    # Re-read non-empty collections to reject a changed list/order during transfer.
    if links and await gallery_links(api, item) != links:
        raise WorkerError("Состав галереи изменился при скачивании")
    return tuple(originals)


def recent(checked, now, ttl):
    return checked > 0 and 0 <= now - checked < ttl


def waiting(stamp, now, max_delay):
    return now < stamp <= now + max_delay


def refresh_due(state, now):
    return not recent(state["checked_at"], now, REFRESH) and not waiting(state["retry_at"], now, RETRY)


def publish_due(state, now):
    if state["gallery"] is None or not recent(state["checked_at"], now, REFRESH):
        return False
    if waiting(state["publish_retry_at"], now, PUBLISH_RETRY):
        return False
    digest = first_digest(state)
    if digest is None:
        return state["published_digest"] is not None  # Never delete an untracked remote item.
    return state["published_digest"] != digest or not recent(state["published_at"], now, REPUBLISH)


def needs_refresh(cache, item, state, now):
    return refresh_due(state, now) or (
        not cache.complete_files(item, state) and not waiting(state["retry_at"], now, RETRY))


def select_items(cache, items, limit, now):
    due = []
    for item in items:
        state = cache.state(item)
        pending = cache.complete_files(item, state) and publish_due(state, now)
        if pending or needs_refresh(cache, item, state, now):
            # Finish a pending publication first, then never checked, then oldest.
            due.append((not pending, state["checked_at"], item))
    due.sort()
    return tuple(row[2] for row in due[:limit])


async def publish(cache, item, client, secret):
    state = cache.state(item)
    if state["gallery"] is None:
        raise WorkerError("Публикация неподтверждённой галереи запрещена")
    digest = first_digest(state)
    headers = {"Authorization": f"Bearer {secret}"}
    if digest is None:
        if state["published_digest"] is None:
            return False
        async with client.stream("DELETE", f"{BASE}/{item}", headers=headers) as response:
            if response.status_code != 204 or response.headers.get("X-ECZ-Thumbnail-Store") != "1":
                raise WorkerError(f"Удаление миниатюры: HTTP {response.status_code}")
    else:
        original = cache.read_blob(item, state["gallery"][0])
        thumbnail = source.make_thumbnail(original)
        url = f"{BASE}/{item}/{digest}.jpg"
        async with client.stream("PUT", url, content=thumbnail,
                                 headers={**headers, "Content-Type": "image/jpeg"}) as response:
            if response.status_code != 204 or response.headers.get("X-ECZ-Thumbnail-Store") != "1":
                raise WorkerError(f"Публикация миниатюры: HTTP {response.status_code}")
        # Confirm actual public bytes, no authorization and no unbounded response.
        async with client.stream("GET", url, headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache"}) as response:
            if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
                raise WorkerError(f"Контроль миниатюры: HTTP {response.status_code}")
            received = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(received) + len(chunk) > source.MAX_THUMB:
                    raise WorkerError("Контрольная миниатюра превышает размер")
                received.extend(chunk)
            if bytes(received) != thumbnail:
                raise WorkerError("Опубликованная миниатюра не совпадает с отправленной")
    cache.save_state(item, {**state, "published_digest": digest, "published_at": time.time(),
                           "publish_retry_at": 0})
    return True


def safe_error(exc):
    return str(exc) if isinstance(exc, (WorkerError, CacheError, MoyskladCheckError)) else type(exc).__name__


def summary(cache, items, now):
    states = [cache.state(item) for item in items]
    return {"catalog": len(items),
            "known": sum(s["gallery"] is not None for s in states),
            "with_photos": sum(bool(s["gallery"]) for s in states),
            "empty": sum(s["gallery"] == [] for s in states),
            "missing_files": sum(s["gallery"] is not None and not cache.complete_files(i, s)
                                 for i, s in zip(items, states)),
            "current": sum(recent(s["checked_at"], now, REFRESH) for s in states),
            "published": sum(bool(first_digest(s)) and first_digest(s) == s["published_digest"] for s in states),
            "pending": sum((s["gallery"] is not None and first_digest(s) != s["published_digest"]) for s in states),
            "bytes": cache.bytes, "quota": cache.max_bytes}


async def cycle(cache, items, limit, fetch, publish_one, stop, *, emit=print, pause=1):
    chosen = select_items(cache, items, limit, time.time())
    counts = dict(selected=len(chosen), processed=0, changed=0, unchanged=0, empty=0, published_this_cycle=0,
                  fetch_errors=0, publish_errors=0, quota_blocked=False)
    consecutive = 0
    started = time.time()
    for item in chosen:
        if stop.is_set():
            break
        state = cache.state(item)
        phase = "fetch"
        try:
            if needs_refresh(cache, item, state, time.time()):
                async with asyncio.timeout(120):
                    gallery = await fetch(item)
                changed = cache.commit_gallery(item, gallery, time.time())
                counts["changed" if changed else "unchanged"] += 1
                counts["empty"] += int(not gallery)
            phase = "publish"
            state = cache.state(item)
            if cache.complete_files(item, state) and publish_due(state, time.time()):
                async with asyncio.timeout(35):
                    counts["published_this_cycle"] += int(await publish_one(item))
            consecutive = 0
        except QuotaError as exc:
            counts["quota_blocked"] = True
            emit(f"[IMAGE WORKER] {safe_error(exc)}; предыдущие фото сохранены")
            break
        except Exception as exc:
            counts[phase + "_errors"] += 1
            consecutive += 1
            state = cache.state(item)
            key, delay = ("retry_at", RETRY) if phase == "fetch" else ("publish_retry_at", PUBLISH_RETRY)
            cache.save_state(item, {**state, key: time.time() + delay})
            emit(f"[IMAGE WORKER] {phase}: {safe_error(exc)}; сохранённое состояние не удаляется")
            if consecutive >= 3:
                emit("[IMAGE WORKER] Три сбоя подряд; пауза до следующего цикла")
                break
        counts["processed"] += 1
        if pause:
            try:
                await asyncio.wait_for(stop.wait(), timeout=pause)
            except TimeoutError:
                pass
    result = {**summary(cache, items, time.time()), **counts, "started_at": started,
              "finished_at": time.time(), "complete": counts["processed"] == len(chosen)
              and not counts["fetch_errors"] and not counts["publish_errors"] and not counts["quota_blocked"]}
    cache.status(result)
    emit(f"[IMAGE WORKER] CYCLE: {result}")
    return result


async def rehearse(root):
    """Use a disposable subdirectory on the real volume and synthetic HTTP only."""
    import httpx
    from PIL import Image
    originals = []
    for fmt in ("WEBP", "PNG", "JPEG"):
        image = io.BytesIO()
        Image.new("RGB", (240, 150), "orange").save(image, fmt)
        originals.append(image.getvalue())
    originals = tuple(originals)
    item = "00000000-0000-4000-8000-000000000001"
    with tempfile.TemporaryDirectory(prefix="rehearse-", dir=root) as tmp:
        cache = Cache(tmp, 2 * 1024**2)
        storage = {}
        def handle(request):
            if request.method == "PUT":
                storage[str(request.url)] = request.content
                return httpx.Response(204, headers={"X-ECZ-Thumbnail-Store": "1"})
            if request.method == "GET":
                return httpx.Response(200, content=storage[str(request.url)])
            raise WorkerError("Неожиданный синтетический запрос")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=False) as client:
            async def fetch(_):
                return originals
            async def submit(i):
                return await publish(cache, i, client, "fixture-only")
            result = await cycle(cache, (item,), 1, fetch, submit, asyncio.Event(), pause=0)
            restored = Cache(tmp, 2 * 1024**2)
            restored.recover()
            state = restored.state(item)
            if (not result["complete"] or result["published"] != 1
                    or state["published_digest"] != hashlib.sha256(originals[0]).hexdigest()
                    or tuple(restored.read_blob(item, row) for row in state["gallery"]) != originals
                    or [row["ext"] for row in state["gallery"]] != ["webp", "png", "jpg"]
                    or select_items(restored, (item,), 1, time.time())):
                raise WorkerError("Репетиция кэша, публикации или возобновления не пройдена")
    print("[IMAGE WORKER] REHEARSE OK: WebP/PNG/JPEG, публикация JPEG/возобновление; временный кэш удалён", flush=True)


async def run(action, confirmation, limit, interval, query):
    token, secret, hosts, quota = validate_environment(action, confirmation, limit, interval, query)
    from app.core.config import settings
    from app.db.database import engine
    try:
        if any(getattr(settings, k.lower(), None) for k in source.FORBIDDEN):
            raise WorkerError("В настройках обнаружены запрещённые секреты")
        if (settings.moysklad_token or None) != token:
            raise WorkerError("Токен настроек не совпадает с изолированным окружением")
        verify_volume(ROOT)
        items = await catalog(engine, query)
        print(f"[IMAGE WORKER] Production-схема и read-only каталог: {len(items)}; том подтверждён", flush=True)
        source.synthetic_check()
        if action == "check":
            print(f"[IMAGE WORKER] CHECK: {summary(Cache(ROOT, quota), items, time.time())}; внешние API не использовались", flush=True)
            return True
        with writer_lock(ROOT):
            if action == "rehearse":
                await rehearse(ROOT)
                return True
            cache = Cache(ROOT, quota)
            cache.recover()
            import httpx
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(signum, stop.set)
            options = dict(timeout=httpx.Timeout(15.0, connect=5.0), follow_redirects=False, trust_env=False)
            async with httpx.AsyncClient(base_url=API, headers={"Authorization": f"Bearer {token}",
                                         "Accept": "application/json;charset=utf-8",
                                         "Accept-Encoding": "gzip"}, **options) as api, \
                       httpx.AsyncClient(**options) as media, httpx.AsyncClient(**options) as uploader:
                async def fetch(item):
                    return await fetch_gallery(api, media, item, token, hosts)
                async def submit(item):
                    return await publish(cache, item, uploader, secret)
                while not stop.is_set():
                    started = time.monotonic()
                    try:
                        await source.store_health(uploader)
                        items = await catalog(engine, query)
                        result = await cycle(cache, items, limit, fetch, submit, stop,
                                             emit=lambda msg: print(msg, flush=True))
                        if action == "once":
                            return result["complete"]
                    except Exception as exc:
                        print(f"[IMAGE WORKER] Ошибка цикла: {safe_error(exc)}", file=sys.stderr, flush=True)
                        try:
                            cache.status({**summary(cache, items, time.time()), "complete": False,
                                          "finished_at": time.time(), "error": safe_error(exc)})
                        except Exception:
                            print("[IMAGE WORKER] Не удалось сохранить статус; см. журнал", file=sys.stderr, flush=True)
                        if action == "once":
                            return False
                    delay = max(60, interval * 60 - (time.monotonic() - started))
                    print(f"[IMAGE WORKER] Следующий цикл через {delay:.0f} с", flush=True)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                return action == "loop"
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "rehearse", "once", "loop"])
    parser.add_argument("--confirm")
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--interval-minutes", type=int, default=3)
    parser.add_argument("--query")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        return 0 if asyncio.run(run(args.action, args.confirm, args.limit, args.interval_minutes, args.query)) else 1
    except Exception as exc:
        print(f"[IMAGE WORKER] ОШИБКА: {safe_error(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
