"""Production unit labels: separate GET-only scan, atomic unit-only write, no Telegram."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys

from app.db.production_safety import ProductionSafetyError, assert_runtime_url
from app.production_moysklad import API, ROOT, MoyskladCheckError, get_json, uid, validate_token

MODE = "ECZ_STOCK_UNITS_MODE"
ACTIVATION = "ECZ_STOCK_UNITS_ACTIVATION"
PERMIT = "sync-product-units"
WORKER_LOCK = 20261229073
PAGE_SIZE = 100
MAX_PAGES = 200
PATHS = frozenset(f"{ROOT}/entity/{kind}" for kind in ("uom", "product", "bundle", "variant"))
FORBIDDEN = ("BOT_TOKEN", "ECZ_BOT_TOKEN", "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS",
             "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "ECZ_IMAGE_UPLOAD_TOKEN",
             "ECZ_BOT_ACTIVATION", "ECZ_NOTIFY_ACTIVATION", "ECZ_WEB_ACTIVATION")


class UnitsError(RuntimeError):
    """Fixed diagnostics; never include API payloads or credentials."""


def validate_environment(action, confirmation=None, interval=6, environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_PRODUCTION_MODE") != "runtime" or environ.get(MODE) != "units-only":
        raise UnitsError("Требуется изолированное production-окружение units-only")
    if any(environ.get(key) for key in FORBIDDEN):
        raise UnitsError("Секреты и активации сторонних сервисов запрещены")
    if type(interval) is not int or not 1 <= interval <= 24:
        raise UnitsError("Интервал должен быть 1–24 часа")
    if action in ("once", "loop"):
        if confirmation != PERMIT or environ.get(ACTIVATION) != PERMIT:
            raise UnitsError("Запись требует активации и явного подтверждения")
    elif confirmation is not None:
        raise UnitsError("Подтверждение допустимо только для once/loop")
    if action in ("preview", "once", "loop"):
        return validate_token(environ.get("MOYSKLAD_TOKEN"))
    if environ.get("MOYSKLAD_TOKEN"):
        raise UnitsError("Для офлайн-проверки обнулите токен МойСклад")
    return None


async def pages(client, path):
    """Fixed endpoints; allow empty bundle/variant lists, validate complete unique pages."""
    if path not in PATHS:
        raise UnitsError("Неподдерживаемый справочник")
    label = path.rsplit("/", 1)[-1]
    result, seen, total = [], set(), None
    for _ in range(MAX_PAGES):
        payload = await get_json(client, path, label,
                                 params={"limit": PAGE_SIZE, "offset": len(result)})
        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            raise UnitsError("Нет метаданных справочника")
        size, rows = payload["meta"].get("size"), payload.get("rows")
        if type(size) is not int or not 0 <= size <= PAGE_SIZE * MAX_PAGES:
            raise UnitsError("Недопустимый размер справочника")
        if total is not None and total != size:
            raise UnitsError("Размер справочника изменился во время загрузки")
        total = size
        if not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, total - len(result)):
            raise UnitsError("Неполная страница справочника")
        for row in rows:
            if not isinstance(row, dict):
                raise UnitsError("Некорректная строка справочника")
            id_ = uid(row.get("id"))
            if id_ in seen:
                raise UnitsError("Повтор UUID в справочнике")
            seen.add(id_)
            result.append(row)
        print(f"[STOCK UNITS] {label}: {len(result)}/{total}", flush=True)
        if len(result) == total:
            return result
    raise UnitsError("Превышен лимит страниц справочника")


async def load_scan(token):
    import httpx
    from app.services.stock_units_service import fetch_unit_labels
    async with httpx.AsyncClient(
        base_url=API,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json;charset=utf-8"},
        timeout=httpx.Timeout(45.0, connect=10.0), follow_redirects=False, trust_env=False,
    ) as client:
        async with asyncio.timeout(480):
            return await fetch_unit_labels(fetcher=lambda path: pages(client, path))


def plan(known, current, labels):
    """Only explicit labels for existing stock IDs. Never delete or guess a unit."""
    if not current.keys() <= known:
        raise UnitsError("Справочник БД содержит посторонние UUID")
    if not labels:
        raise UnitsError("Пустой результат API")
    matched = {key: value for key, value in labels.items() if key in known}
    if not matched:
        raise UnitsError("Нет соответствий с локальным каталогом")
    if any(not isinstance(value, str) or not value.strip() or len(value) > 60
           or " ".join(value.split()) != value or any(ord(c) < 32 for c in value)
           for value in matched.values()):
        raise UnitsError("API вернул недопустимую единицу")
    expected = current | matched
    report = {
        "total": len(known), "before": len(current), "matched": len(matched),
        "new": len(matched.keys() - current.keys()),
        "changed": sum(key in current and current[key] != value for key, value in matched.items()),
        "retained": len(current.keys() - matched.keys()),
        "with_unit": len(expected), "without_unit": len(known) - len(expected),
        "outside_stock": len(labels) - len(matched),
    }
    return expected, report


async def inventory(conn):
    from sqlalchemy import text
    known = set((await conn.scalars(text("SELECT moysklad_id FROM public.stock_items"))).all())
    current = dict((await conn.execute(text(
        "SELECT moysklad_id, unit_name FROM public.stock_product_units"
    ))).tuples().all())
    if not current.keys() <= known:
        raise UnitsError("Справочник БД содержит посторонние UUID")
    return known, current


async def read_status(conn, labels=None):
    from sqlalchemy import text
    from app.services.production_stock_baseline import check_schema
    async with conn.begin():
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
        await conn.run_sync(lambda c: check_schema(c, read_only=True))
        known, current = await inventory(conn)
        if labels is not None:
            return plan(known, current, labels)[1]
        return {"total": len(known), "with_unit": len(current), "without_unit": len(known) - len(current)}


async def persist(conn, labels):
    """Caller owns the write transaction and stock advisory lock."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from app.services.stock_units_service import sync_unit_labels
    known, current = await inventory(conn)
    expected, report = plan(known, current, labels)
    async with AsyncSession(bind=conn, join_transaction_mode="rollback_only") as session:
        async with session.begin():
            matched, _ = await sync_unit_labels(session, labels, apply=True)
            await session.flush()
            if matched != report["matched"]:
                raise UnitsError("Число записанных единиц не совпало с планом")
    after_known, after = await inventory(conn)
    if after_known != known or after != expected:
        raise UnitsError("Контроль записанных единиц не пройден")
    return report


async def write_scan(conn, labels, pid):
    from sqlalchemy import text
    from app.production_stock_worker import lock_transaction
    async with conn.begin():
        await lock_transaction(conn)  # same short DB write lock as production stock refresh
        if await conn.scalar(text("SELECT pg_backend_pid()")) != pid:
            raise UnitsError("Сессия блокировки потеряна")
        return await persist(conn, labels)


async def rehearsal(conn):
    """Synthetic rows only in empty rehearsal DB; always roll back."""
    from sqlalchemy import text
    from app.production_stock_worker import lock_transaction
    from app.services.production_stock_baseline import require_empty_tables
    from app.models.stock import StockItem
    from sqlalchemy.ext.asyncio import AsyncSession

    first = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    second = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    tx = await conn.begin()
    try:
        await lock_transaction(conn)
        await require_empty_tables(conn, include_stock=True)
        async with AsyncSession(bind=conn, join_transaction_mode="rollback_only") as session:
            async with session.begin():
                for id_ in (first, second):
                    session.add(StockItem(moysklad_id=id_, name="Synthetic", stock=0, reserve=0, free_on_hand=0))
                await session.flush()
        await persist(conn, {first: "кг", second: "шт"})
        result = await persist(conn, {first: "л"})
        if result["changed"] != 1 or result["retained"] != 1 or result["with_unit"] != 2:
            raise UnitsError("Пробная запись не подтверждена")
        for table in ("stock_events", "stock_warehouse_events", "stock_notifications"):
            if await conn.scalar(text(f"SELECT count(*) FROM public.{table}")) != 0:
                raise UnitsError("Обнаружены посторонние события в rehearsal")
    finally:
        await tx.rollback()
    if await read_status(conn) != {"total": 0, "with_unit": 0, "without_unit": 0}:
        raise UnitsError("Откат rehearsal не подтверждён")
    emit("REHEARSE OK", result)


def emit(label, result):
    print(f"[STOCK UNITS] {label} {json.dumps(result, ensure_ascii=False, sort_keys=True)}", flush=True)


def safe_error(exc):
    if isinstance(exc, (UnitsError, MoyskladCheckError, ProductionSafetyError)):
        return str(exc)
    return type(exc).__name__


async def cycle(conn, token, *, write, pid=None):
    emit("CHECK", await read_status(conn))
    scan = await load_scan(token)
    emit("SCAN", {"cards": scan.scanned, "uoms": scan.uoms, "explicit_labels": len(scan.labels)})
    if write:
        emit("COMMIT", await write_scan(conn, scan.labels, pid))
    else:
        emit("PREVIEW", await read_status(conn, scan.labels))


async def run(action, confirmation=None, interval=6):
    token = validate_environment(action, confirmation, interval)
    from app.core.config import settings
    from app.db.database import engine
    from sqlalchemy import text
    try:
        if any(getattr(settings, key.lower(), None) for key in FORBIDDEN):
            raise UnitsError("В настройках обнаружены запрещённые секреты")
        assert_runtime_url(engine.url)
        async with engine.connect() as conn:
            if action == "check":
                emit("CHECK", await read_status(conn))
                return
            if action == "rehearse":
                await rehearsal(conn)
                return
            if action == "preview":
                await cycle(conn, token, write=False)
                return
            # One writer across the entire scan, including network fetch, but no open tx during network/sleep.
            await read_status(conn)
            pid = await conn.scalar(text("SELECT pg_backend_pid()"))
            locked = await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK})
            await conn.commit()
            if not locked:
                raise UnitsError("Другой worker единиц уже запущен")
            try:
                if action == "once":
                    await cycle(conn, token, write=True, pid=pid)
                    return
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                try:
                    loop.add_signal_handler(signal.SIGTERM, stop.set)
                except (NotImplementedError, RuntimeError):
                    pass
                failures = 0
                while not stop.is_set():
                    actual_pid = await conn.scalar(text("SELECT pg_backend_pid()"))
                    await conn.commit()
                    if actual_pid != pid:
                        raise UnitsError("Сессия блокировки потеряна")
                    try:
                        await cycle(conn, token, write=True, pid=pid)
                        failures = 0
                    except Exception as exc:
                        failures += 1
                        print(f"[STOCK UNITS] Ошибка цикла: {safe_error(exc)}; предыдущие записи сохраняются",
                              file=sys.stderr, flush=True)
                    delay = min(interval * 3600, 300 * 2 ** min(failures - 1, 4)) if failures else interval * 3600
                    print(f"[STOCK UNITS] Следующий цикл через {delay} с", flush=True)
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                    except TimeoutError:
                        pass
            finally:
                try:
                    await conn.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK})
                    await conn.commit()
                finally:
                    await conn.invalidate()
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "rehearse", "preview", "once", "loop"))
    parser.add_argument("--confirm")
    parser.add_argument("--interval-hours", type=int, default=6)
    args = parser.parse_args(argv)
    try:
        asyncio.run(run(args.action, args.confirm, args.interval_hours))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"[STOCK UNITS] ОШИБКА: {safe_error(exc)}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
