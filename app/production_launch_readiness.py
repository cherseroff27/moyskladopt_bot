"""D7.1: aggregate, offline production launch readiness (never starts services)."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
import sys

from app.db.production_safety import assert_runtime_url
from app.production_bot import POLLING_LOCK_ID
from app.services.production_image_reader import ROOT, status_snapshot

FORBIDDEN = (
    "BOT_TOKEN", "MOYSKLAD_TOKEN", "ECZ_IMAGE_UPLOAD_TOKEN",
    "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS",
    "ECZ_BOT_ACTIVATION", "ECZ_WEB_ACTIVATION", "ECZ_STOCK_WORKER_ACTIVATION",
    "ECZ_IMAGE_WORKER_ACTIVATION", "ECZ_BOT_PILOT_IDS",
)


class LaunchError(RuntimeError):
    """Fixed diagnostic only."""


def validate_environment(environ=None):
    environ = os.environ if environ is None else environ
    if (environ.get("ECZ_PRODUCTION_MODE") != "runtime"
            or environ.get("ECZ_LAUNCH_CHECK_MODE") != "read-only"):
        raise LaunchError("Требуется изолированное окружение launch-check")
    if any(environ.get(key) for key in FORBIDDEN):
        raise LaunchError("Токены, списки доступа и активация сервисов запрещены")


def assess(stock, images, counts, polling_busy):
    blockers, warnings = [], []
    if not stock or not stock["fresh"]:
        blockers.append("Нет согласованного свежего снимка остатков обеих точек")
    if counts["catalog"] == 0:
        blockers.append("Рабочий каталог пуст")
    image_counts = images.get("counts")
    if (not image_counts or images["status"] not in ("ok", "warning") or images["stale"]):
        blockers.append("Нет свежего успешного цикла фотографий")
    elif (image_counts["missing_files"] or not image_counts["published"]
          or image_counts["bytes"] > image_counts["quota"]):
        blockers.append("Целостность, публикация или квота кэша фотографий не подтверждены")
    else:
        if image_counts["waiting"] or image_counts["pending"]:
            warnings.append("Первичное заполнение фотографий ещё продолжается")
        if image_counts["catalog"] != counts["catalog"]:
            warnings.append("Каталог изменился после последнего цикла фотографий")
    if polling_busy:
        blockers.append("Блокировка рабочего polling занята")
    if any(counts[key] for key in ("pending", "sending", "failed")):
        blockers.append("Очередь уведомлений требует отдельной проверки; отправка запрещена")
    if counts["clients"]:
        warnings.append("Для пилота нужно отдельно подтвердить принадлежность всех имеющихся клиентов")
    return {"ready": not blockers, "blockers": blockers, "warnings": warnings}


async def inspect_database(engine):
    from sqlalchemy import text
    from app.production_stock_worker import generation, verify_values, WorkerError
    from run_production_application import check_schema

    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            await conn.run_sync(check_schema)
            try:
                state = await generation(conn)
                values = await verify_values(conn, state)
            except WorkerError:
                stock = None
            else:
                now = datetime.now(timezone.utc)
                age = max((now - stamp).total_seconds() for stamp in (state.stamp, *state.warehouses))
                stock = dict(values, completed_at=state.stamp.isoformat(),
                             age_seconds=round(age), fresh=0 <= age <= 1800)
            counts = dict((await conn.execute(text("""
                SELECT
                  (SELECT count(*) FROM public.classification_products
                   WHERE in_catalog AND is_working AND NOT archived) AS catalog,
                  (SELECT count(*) FROM public.clients) AS clients,
                  (SELECT count(*) FROM public.stock_subscriptions) AS subscriptions,
                  (SELECT count(*) FROM public.supply_requests) AS requests,
                  (SELECT count(*) FROM public.stock_notifications WHERE status='pending') AS pending,
                  (SELECT count(*) FROM public.stock_notifications WHERE status='sending') AS sending,
                  (SELECT count(*) FROM public.stock_notifications WHERE status='failed') AS failed,
                  (SELECT count(*) FROM public.stock_notifications WHERE status='sent') AS sent,
                  (SELECT count(*) FROM public.stock_notifications WHERE status='skipped') AS skipped
            """))).mappings().one())
            busy = await conn.scalar(text("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks WHERE locktype='advisory'
                    AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                    AND classid::bigint=:hi AND objid::bigint=:lo AND objsubid=1 AND granted
                )
            """), {"hi": POLLING_LOCK_ID >> 32, "lo": POLLING_LOCK_ID & 0xffffffff})
    return stock, counts, bool(busy)


async def snapshot(engine):
    stock, counts, busy = await inspect_database(engine)
    images = status_snapshot()
    return {"stock": stock, "images": images, "counts": counts, "polling_busy": busy,
            **assess(stock, images, counts, busy)}


async def check():
    validate_environment()
    from app.core.config import settings
    from app.db.database import engine
    from run_production_application import assert_no_external_credentials

    try:
        assert_no_external_credentials(settings)
        if not os.statvfs(ROOT).f_flag & os.ST_RDONLY:
            raise LaunchError("Кэш фотографий должен быть подключён строго read-only")
        report = await snapshot(engine)
    finally:
        await engine.dispose()
    print("[LAUNCH CHECK] PostgreSQL 18: схема, роль, метка; кэш RO; внешние API отключены", flush=True)
    print("[LAUNCH CHECK] " + json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    return 0 if report["ready"] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check"])
    parser.parse_args(argv)
    try:
        return asyncio.run(check())
    except LaunchError as exc:
        print(f"[LAUNCH CHECK] ОШИБКА: {exc}", file=sys.stderr)
    except Exception as exc:
        print(f"[LAUNCH CHECK] ОШИБКА: {type(exc).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
