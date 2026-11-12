"""Создать одну таблицу для единиц измерения ТОЛЬКО в тестовой БД.

python apply_product_units.py            # проверка
python apply_product_units.py --apply    # create table, не трогает товары и остатки
"""
import argparse
import asyncio
import os
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.core.config import settings
from app.db.database import engine
from app.models.stock import StockItem  # Регистрируем FK в общей SQLAlchemy Base.metadata.
from app.models.stock_unit import StockUnit


async def main(apply: bool) -> None:
    if settings.DB_NAME != "moyskladopt_bot_test_db":
        raise RuntimeError("Разрешена только тестовая БД")
    async with engine.begin() as connection:
        actual = await connection.scalar(text("SELECT current_database()"))
        if actual != "moyskladopt_bot_test_db":
            raise RuntimeError("Неверная PostgreSQL")
        parent = await connection.scalar(text("SELECT to_regclass('public.stock_items')"))
        if parent is None:
            raise RuntimeError("Сначала создайте основные таблицы каталога")
        existing = await connection.scalar(text("SELECT to_regclass('public.stock_product_units')"))
        print(f"[UNITS] БД: {actual}; таблица: {'есть' if existing else 'нет'}")
        if apply:
            await connection.run_sync(StockUnit.__table__.create, checkfirst=True)
            print("[UNITS] Таблица проверена/создана. Данные товаров не менялись.")
        else:
            print("[UNITS] Просмотр без записи")
    await engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--apply", action="store_true")
    a = p.parse_args()
    asyncio.run(main(a.apply))
