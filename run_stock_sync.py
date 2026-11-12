"""Ручной безопасный запуск синхронизации остатков только в тестовую БД.

python run_stock_sync.py             # просмотр, БД не меняется
python run_stock_sync.py --apply     # сохранение в ТЕСТОВУЮ PostgreSQL
"""
import argparse
import asyncio
import os

# ВАЖНО: выбрать БД ДО первого импорта app.core.config/app.db.database.
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.core.config import settings
from app.db.database import async_session_factory, engine
from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.stock import fetch_full_stock
from app.services.stock_sync_service import sync_stock_snapshot


async def main(apply: bool) -> None:
    if settings.DB_NAME != "moyskladopt_bot_test_db":
        raise RuntimeError("Неверная база данных: синхронизация остановлена")
    if not settings.moysklad_token:
        raise RuntimeError("В .env отсутствует MOYSKLAD_TOKEN (только GET-запросы)")

    try:
        async with engine.connect() as connection:
            actual_db = (await connection.execute(text("SELECT current_database()"))).scalar_one()
            if actual_db != "moyskladopt_bot_test_db":
                raise RuntimeError(f"Подключение к запрещённой базе: {actual_db}")
            for table in ("stock_items", "stock_events", "stock_sync_state"):
                exists = (await connection.execute(
                    text("SELECT to_regclass(:table)"), {"table": "public." + table}
                )).scalar_one()
                if not exists:
                    raise RuntimeError(f"Таблица {table} отсутствует. Сначала выполните alembic upgrade head для тестовой БД")
        print(f"[STOCK] Подключение: {actual_db}")
        print("[STOCK] API МойСклад: только GET /report/stock/all")
        rows = await fetch_full_stock()
        print(f"[STOCK] Получено {len(rows)} строк отчёта")

        async with async_session_factory() as session:
            async with session.begin():
                result = await sync_stock_snapshot(session, rows, apply=apply)

        print("[STOCK] Режим:", "СОХРАНЕНИЕ" if apply else "ПРОСМОТР БЕЗ ЗАПИСИ")
        print("[STOCK] Первый снимок:", "да — события не формируются" if result.first_snapshot else "нет")
        print("[STOCK] Событий доступности:", len(result.events))
        for event in result.events[:20]:
            print(f"  {event.kind}: {event.name}: {event.before} -> {event.after}")
        if len(result.events) > 20:
            print(f"  ... ещё {len(result.events) - 20} событий")
        print("[STOCK] Сообщений в Telegram отправлено: 0")
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Синхронизация остатков МойСклад в тестовую PostgreSQL")
    parser.add_argument("--apply", action="store_true", help="записать снимок и события в тестовую БД")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
