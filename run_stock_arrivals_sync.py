"""Сохранение проведённых приёмок и перемещений в тестовой PostgreSQL."""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from run_stock_worker import MAIN_STORE_ID, SAMPLE_STORE_ID

TEST_DB = "moyskladopt_bot_test_db"


async def run(args: argparse.Namespace) -> None:
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Запустите скрипт отдельным процессом до импорта настроек приложения")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME=TEST_DB)

    from app.db.database import async_session_factory, engine
    from app.integrations.moysklad.client import close_moysklad_http_client
    from app.integrations.moysklad.stock_arrivals import fetch_stock_arrivals
    from app.integrations.moysklad.stock_warehouse import fetch_stores, validate_store_mapping
    from app.models.stock_arrival import (
        StockArrivalDocument, StockArrivalEvent, StockArrivalItem,
        StockArrivalNotificationStart, StockArrivalRestockWindow,
    )
    from app.services.purchase_history_service import MSK
    from app.services.stock_arrival_notification_service import notification_schema_ready
    from app.services.stock_arrival_service import STOCK_ARRIVAL_LOCK, save_arrival_snapshot

    engine.echo = False
    tables = (StockArrivalDocument.__table__, StockArrivalItem.__table__)
    try:
        url = engine.url
        if url.host != "localhost" or url.port != 55432 or url.database != TEST_DB:
            raise RuntimeError("Разрешена только локальная тестовая PostgreSQL")
        async with async_session_factory.begin() as session:
            if await session.scalar(text("SELECT current_database()")) != TEST_DB:
                raise RuntimeError("Сервер подтвердил другое имя базы")
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": STOCK_ARRIVAL_LOCK})
            if args.worker and not await notification_schema_ready(session):
                print("[ARRIVALS] Уведомления о поступлениях ещё не включены.")
                return
            if args.init_schema or args.init_notifications:
                required_tables = list(tables)
                if args.init_notifications:
                    required_tables.extend(model.__table__ for model in (
                        StockArrivalEvent, StockArrivalNotificationStart, StockArrivalRestockWindow,
                    ))
                for table in required_tables:
                    exists = await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table.name}"})
                    if exists is None:
                        raise RuntimeError("Сначала примените Alembic через run_schema_migrations.py; отсутствует " + table.name)
                if args.init_notifications:
                    await session.execute(insert(StockArrivalNotificationStart).values(id=1)
                                          .on_conflict_do_nothing(index_elements=["id"]))
                    started_at = (await session.get(StockArrivalNotificationStart, 1)).started_at
            else:
                for table in tables:
                    if await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table.name}"}) is None:
                        raise RuntimeError("Сначала примените Alembic через run_schema_migrations.py")

                end = datetime.now(MSK).replace(tzinfo=None, microsecond=0) + timedelta(seconds=1)
                start = end - timedelta(days=args.days)
                mapping = validate_store_mapping(await fetch_stores(), {"main": MAIN_STORE_ID, "sample": SAMPLE_STORE_ID})
                documents = await fetch_stock_arrivals(mapping["main"], mapping["sample"], start, end,
                                                       max_documents=args.max_documents)
                result = await save_arrival_snapshot(session, documents, start, end)
        if args.init_notifications:
            print(f"[ARRIVALS] Очередь поступлений готова · точка отсчёта {started_at.astimezone(MSK):%d.%m.%Y %H:%M:%S} МСК.")
        elif args.init_schema:
            print("[ARRIVALS] Таблицы поступлений проверены; схема создаётся только Alembic.")
        else:
            print(f"[ARRIVALS] Период МСК: {start:%d.%m.%Y %H:%M:%S} — {end:%d.%m.%Y %H:%M:%S} (конец исключён)")
            print(f"[ARRIVALS] Приёмок: {sum(doc.kind == 'supply' for doc in documents)}; "
                  f"перемещений: {sum(doc.kind == 'move' for doc in documents)}; "
                  f"товарных позиций: {sum(len(doc.items) for doc in documents)}")
            print(f"[ARRIVALS] Добавлено: {result.added}; изменено: {result.changed}; "
                  f"без изменений: {result.unchanged}; больше не входят в выборку: {result.inactive}")
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--init-schema", action="store_true", help="Проверить таблицы поступлений после Alembic")
    mode.add_argument("--init-notifications", action="store_true", help="Подготовить события и сохранить точку отсчёта")
    mode.add_argument("--apply", action="store_true", help="Сохранить документы в тестовой БД")
    mode.add_argument("--worker", action="store_true", help="Сохранить документы после включения уведомлений")
    parser.add_argument("--days", type=int, default=7, choices=range(1, 32), metavar="1–31")
    parser.add_argument("--max-documents", type=int, default=300, choices=range(1, 2001), metavar="1–2000")
    try:
        asyncio.run(run(parser.parse_args()))
    except httpx.HTTPStatusError as exc:
        print(f"[ARRIVALS] МойСклад вернул HTTP {exc.response.status_code} для {exc.request.url.path}")
        return 1
    except (ValueError, RuntimeError, httpx.RequestError) as exc:
        print(f"[ARRIVALS] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
