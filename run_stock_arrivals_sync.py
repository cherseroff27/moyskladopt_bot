"""Сохранение проведённых приёмок и перемещений в тестовой PostgreSQL."""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta

import httpx
from sqlalchemy import text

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
    from app.models.stock_arrival import StockArrivalDocument, StockArrivalItem
    from app.services.purchase_history_service import MSK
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
            if args.init_schema:
                conn = await session.connection()
                for table in tables:
                    await conn.run_sync(table.create, checkfirst=True)
            else:
                for table in tables:
                    if await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table.name}"}) is None:
                        raise RuntimeError("Сначала выполните python run_stock_arrivals_sync.py --init-schema")

                end = datetime.now(MSK).replace(tzinfo=None, microsecond=0) + timedelta(seconds=1)
                start = end - timedelta(days=args.days)
                mapping = validate_store_mapping(await fetch_stores(), {"main": MAIN_STORE_ID, "sample": SAMPLE_STORE_ID})
                documents = await fetch_stock_arrivals(mapping["main"], mapping["sample"], start, end,
                                                       max_documents=args.max_documents)
                result = await save_arrival_snapshot(session, documents, start, end)
        if args.init_schema:
            print("[ARRIVALS] Таблицы поступлений готовы в тестовой PostgreSQL.")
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
    mode.add_argument("--init-schema", action="store_true", help="Создать таблицы поступлений в тестовой БД")
    mode.add_argument("--apply", action="store_true", help="Сохранить документы в тестовой БД")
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
