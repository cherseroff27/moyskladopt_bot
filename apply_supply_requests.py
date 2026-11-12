"""Безопасная установка таблиц B1 ТОЛЬКО в тестовой PostgreSQL.

python apply_supply_requests.py            # проверка без изменений
python apply_supply_requests.py --apply    # создать 2 таблицы, идемпотентно
"""
import argparse
import asyncio
import os
import sys

if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
    raise RuntimeError("Настройки БД были импортированы до выбора тестовой БД")
os.environ["DB_HOST"] = "localhost"
os.environ["DB_PORT"] = "55432"
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.core.config import settings
from app.db.database import engine
from app.models.client import Client  # noqa: F401 - FK
from app.models.stock import StockItem  # noqa: F401 - FK
from app.models.supply_request import SupplyRequest, SupplyRequestHistory


async def run(apply: bool) -> None:
    if settings.DB_HOST != "localhost" or settings.DB_PORT != 55432 or settings.DB_NAME != "moyskladopt_bot_test_db":
        raise RuntimeError("Разрешена только локальная тестовая БД localhost:55432")
    try:
        async with engine.begin() as conn:
            name = await conn.scalar(text("SELECT current_database()"))
            if name != "moyskladopt_bot_test_db":
                raise RuntimeError(f"Остановлено: сервер ответил БД {name!r}")
            for name in ("clients", "stock_items"):
                found = await conn.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"})
                if not found:
                    raise RuntimeError(f"Отсутствует базовая таблица {name}")
            for name in ("supply_requests", "supply_request_history"):
                found = await conn.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"})
                print(f"[B1] {name}: {'создана' if found else 'отсутствует'}")
            if apply:
                await conn.run_sync(SupplyRequest.__table__.create, checkfirst=True)
                await conn.run_sync(SupplyRequestHistory.__table__.create, checkfirst=True)
                print("[B1] Схема проверена/создана в тестовой БД. МойСклад не затронут.")
            else:
                print("[B1] Проверка без изменений. Для создания: --apply")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.apply))
