"""Единицы измерения каталога: GET МойСклад -> тестовая PostgreSQL.

python run_stock_unit_sync.py           # preview
python run_stock_unit_sync.py --apply  # записать единицы в локальную таблицу
"""
import argparse
import asyncio
import os
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.core.config import settings
from app.db.database import async_session_factory, engine
from app.integrations.moysklad.client import close_moysklad_http_client
from app.services.stock_units_service import fetch_unit_labels, sync_unit_labels


async def main(apply: bool) -> None:
    if settings.DB_NAME != "moyskladopt_bot_test_db":
        raise RuntimeError("Доступна только тестовая БД")
    print("[UNITS] МойСклад: только GET; база: moyskladopt_bot_test_db")
    try:
        async with engine.connect() as conn:
            name = await conn.scalar(text("SELECT current_database()"))
            exists = await conn.scalar(text("SELECT to_regclass('public.stock_product_units')"))
        if name != "moyskladopt_bot_test_db" or exists is None:
            raise RuntimeError("Сначала выполните python apply_product_units.py --apply")
        scan = await fetch_unit_labels()
        print(f"[UNITS] Прочитано товарных карточек: {scan.scanned}; единиц в справочнике: {scan.uoms}")
        async with async_session_factory() as session:
            async with session.begin():
                matched, unmatched = await sync_unit_labels(session, scan.labels, apply=apply)
        print(f"[UNITS] Сопоставлено с каталогом: {matched}; вне локального каталога: {unmatched}")
        print("[UNITS] Записано в тестовую БД" if apply else "[UNITS] Просмотр без записи")
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    asyncio.run(main(args.apply))
