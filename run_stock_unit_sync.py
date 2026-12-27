"""Единицы измерения каталога: GET МойСклад -> тестовая PostgreSQL.

python run_stock_unit_sync.py           # preview
python run_stock_unit_sync.py --apply  # записать единицы в локальную таблицу
"""
import argparse
import asyncio
import os

from app.db.safety import TEST_DB_NAME, assert_test_database

os.environ["DB_NAME"] = TEST_DB_NAME

from sqlalchemy import text
from app.db.database import async_session_factory, engine
from app.integrations.moysklad.client import close_moysklad_http_client
from app.services.stock_units_service import fetch_unit_labels, sync_unit_labels


async def main(apply: bool) -> None:
    try:
        assert_test_database(engine)
        print(f"[UNITS] МойСклад: только GET; база: {TEST_DB_NAME}")
        async with engine.connect() as conn:
            name = await conn.scalar(text("SELECT current_database()"))
            if name != TEST_DB_NAME:
                raise RuntimeError(f"Сервер подтвердил другую БД: {name!r}")
            exists = await conn.scalar(text("SELECT to_regclass('public.stock_product_units')"))
        if exists is None:
            raise RuntimeError("Сначала проверьте схему: python run_schema_audit.py. Для обновления используйте run_schema_migrations.py с --apply и --backup.")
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
