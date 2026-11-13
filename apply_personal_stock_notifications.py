"""Идемпотентное обновление очереди C1.4 в локальной тестовой PostgreSQL."""
import argparse
import asyncio
import os
import sys

from sqlalchemy import text


async def run() -> None:
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Конфигурация БД загружена до выбора тестового окружения")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME="moyskladopt_bot_test_db")
    from app.db.database import engine
    from app.models.personal_stock_preference import PersonalStockPreference
    from app.models.stock_notification import StockNotification

    try:
        url = engine.url
        if url.host not in ("localhost", "127.0.0.1", "::1") or url.port != 55432 or url.database != "moyskladopt_bot_test_db":
            raise RuntimeError("Обновление разрешено только для локальной тестовой БД")
        async with engine.begin() as conn:
            if await conn.scalar(text("SELECT current_database()")) != "moyskladopt_bot_test_db":
                raise RuntimeError("Сервер подтвердил другое имя базы")
            await conn.execute(text("SELECT pg_advisory_xact_lock(2026111304)"))
            for name in ("clients", "stock_notifications", "purchase_history_sync_state", "purchase_history_lines"):
                if not await conn.scalar(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": f"public.{name}"}):
                    raise RuntimeError(f"Нет таблицы {name}. Сначала установите складскую очередь и C1.2.")
            await conn.run_sync(PersonalStockPreference.__table__.create, checkfirst=True)
            await conn.execute(text(
                "ALTER TABLE public.stock_notifications ADD COLUMN IF NOT EXISTS "
                "source VARCHAR(12) NOT NULL DEFAULT 'subscription'"
            ))
            await conn.execute(text("""
                DO $$ BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE
                        conrelid = 'public.stock_notifications'::regclass AND conname = 'ck_stock_notification_source') THEN
                        ALTER TABLE public.stock_notifications ADD CONSTRAINT ck_stock_notification_source
                            CHECK (source IN ('subscription', 'personal'));
                    END IF;
                END $$
            """))
            index = next(i for i in StockNotification.__table__.indexes if i.name == "uq_personal_stock_open_client")
            await conn.run_sync(index.create, checkfirst=True)
        print("[C1.4] Настройки согласия и очередь готовы в тестовой БД.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", required=True)
    parser.parse_args()
    asyncio.run(run())
