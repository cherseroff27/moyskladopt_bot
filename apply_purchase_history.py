"""C1.1: проверка/создание таблиц ТОЛЬКО в локальной тестовой PostgreSQL.

python apply_purchase_history.py
python apply_purchase_history.py --apply
"""
import argparse
import asyncio
import os
import sys

if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
    raise RuntimeError("Сначала выберите тестовую БД, затем импортируйте настройки")
os.environ["DB_HOST"] = "localhost"
os.environ["DB_PORT"] = "55432"
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from sqlalchemy import text
from app.db.database import engine
from app.models.client import Client  # noqa: F401
from app.models.purchase_history import PurchaseHistoryLine, PurchaseHistorySyncState


def assert_test_engine() -> None:
    url = engine.url
    if url.host not in ("localhost", "127.0.0.1", "::1") or url.port != 55432 or url.database != "moyskladopt_bot_test_db":
        raise RuntimeError("Разрешена только тестовая БД на localhost:55432")


async def main(apply: bool) -> None:
    assert_test_engine()
    try:
        async with engine.begin() as conn:
            actual = await conn.scalar(text("SELECT current_database()"))
            if actual != "moyskladopt_bot_test_db":
                raise RuntimeError("Подключение не к тестовой базе")
            if await conn.scalar(text("SELECT to_regclass('public.clients')")) is None:
                raise RuntimeError("Нет таблицы clients — сначала настройте базовую схему")
            for table in (PurchaseHistoryLine.__table__, PurchaseHistorySyncState.__table__):
                existing = await conn.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{table.name}"})
                print(f"[C1.1] {table.name}: {'уже есть' if existing else 'отсутствует'}")
                if apply:
                    await conn.run_sync(table.create, checkfirst=True)
            print("[C1.1] Таблицы готовы" if apply else "[C1.1] Проверка без изменений; для создания: --apply")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.apply))
