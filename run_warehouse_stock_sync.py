"""Два склада ЕЦЗ: только чтение API; запись ТОЛЬКО в тестовую PostgreSQL.

python run_warehouse_stock_sync.py --list-stores
python run_warehouse_stock_sync.py               # проверка / dry-run
python run_warehouse_stock_sync.py --apply       # сохранить снимок
"""
import argparse
import asyncio
import os
from pathlib import Path
from uuid import UUID

# Установить до первого импорта app.core.config / app.db.database.
os.environ["DB_NAME"] = "moyskladopt_bot_test_db"

from dotenv import dotenv_values
from sqlalchemy import text

from app.core.config import settings
from app.db.database import async_session_factory, engine
from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.stock import fetch_full_stock
from app.integrations.moysklad.stock_warehouse import (
    EXPECTED_STORE_NAMES, fetch_stores, fetch_warehouse_quantities,
    validate_store_mapping,
)
from app.models.stock_warehouse import WAREHOUSE_NAMES
from app.services.stock_arrival_notification_service import notification_schema_ready
from app.services.stock_sync_service import sync_stock_snapshot
from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot
from app.services.low_stock_policy import DECREASE_EVENT

ROOT = Path(__file__).resolve().parent
WAREHOUSE_CONFIG = ROOT / ".env.warehouses"


def load_store_mapping() -> dict[str, str]:
    if not WAREHOUSE_CONFIG.is_file():
        raise RuntimeError("Нет .env.warehouses. Скопируйте .env.warehouses.example и впишите два UUID из --list-stores")
    values = dotenv_values(WAREHOUSE_CONFIG)
    mapping = {
        "main": values.get("STOCK_MAIN_STORE_ID"),
        "sample": values.get("STOCK_SAMPLE_STORE_ID"),
    }
    for code, value in mapping.items():
        if not value:
            raise RuntimeError(f"Не указан UUID склада {code} в .env.warehouses")
        try:
            mapping[code] = str(UUID(value))
        except (TypeError, ValueError, AttributeError) as exc:
            raise RuntimeError(f"Неверный UUID склада {code}") from exc
    return mapping


async def check_database() -> None:
    if settings.DB_NAME != "moyskladopt_bot_test_db":
        raise RuntimeError("Подключение разрешено только к тестовой БД")
    async with engine.connect() as connection:
        actual = (await connection.execute(text("SELECT current_database()"))).scalar_one()
        if actual != "moyskladopt_bot_test_db":
            raise RuntimeError(f"Запрещённая база {actual}")
        for table in (
            "stock_items", "stock_events", "stock_sync_state", "stock_subscriptions",
            "stock_warehouse_items", "stock_warehouse_events", "stock_warehouse_sync_state",
        ):
            exists = (await connection.execute(
                text("SELECT to_regclass(:name)"), {"name": "public." + table},
            )).scalar_one()
            if not exists:
                raise RuntimeError(f"Нет таблицы {table}. Примените новую Alembic-миграцию к тестовой БД.")
    print("[WAREHOUSE] БД: moyskladopt_bot_test_db")


async def main(*, list_stores: bool, apply: bool) -> None:
    if not settings.moysklad_token:
        raise RuntimeError("Нет MOYSKLAD_TOKEN в .env")
    print("[WAREHOUSE] МойСклад: только HTTP GET. Никаких POST/PATCH/DELETE")
    try:
        stores = await fetch_stores()
        if list_stores:
            for store in stores:
                print(f"{'[АРХИВ] ' if store.archived else ''}{store.name} — {store.id}")
            print("[WAREHOUSE] Сопоставьте UUID с двумя складами и заполните .env.warehouses")
            return
        mapping = validate_store_mapping(stores, load_store_mapping())
        for code, uuid in mapping.items():
            print(f"[WAREHOUSE] {WAREHOUSE_NAMES[code]}: {uuid}")

        await check_database()
        catalog = await fetch_full_stock()
        catalog_ids = {r.moysklad_id for r in catalog}
        quantities = await fetch_warehouse_quantities(mapping, catalog_ids=catalog_ids)
        print(f"[WAREHOUSE] Товарных позиций в каталоге: {len(catalog)}")
        print(f"[WAREHOUSE] Строк с данными по выбранным складам: {len(quantities)}")
        for code in WAREHOUSE_NAMES:
            count = sum(1 for q in quantities if q.warehouse_code == code and q.free_on_hand > 0)
            print(f"[WAREHOUSE] {WAREHOUSE_NAMES[code]} — товаров с положительным остатком: {count}")

        async with async_session_factory() as session:
            async with session.begin():
                global_summary = await sync_stock_snapshot(session, catalog, apply=apply)
                track_restock = apply and await notification_schema_ready(session)
                summary = await sync_warehouse_snapshot(
                    session, catalog, quantities, apply=apply, record_restock_windows=track_restock,
                )

        print("[WAREHOUSE] Режим:", "СОХРАНЕНИЕ В ТЕСТОВУЮ БД" if apply else "ПРОСМОТР (без записи)")
        print("[WAREHOUSE] Первый снимок складов:", ", ".join(summary.first_warehouses) or "нет")
        print("[WAREHOUSE] Товары, исчезнувшие из полного каталога:", global_summary.missing_from_report)
        print("[WAREHOUSE] Из них с прежним положительным остатком (общий):", global_summary.stale_zeroed)
        for code in WAREHOUSE_NAMES:
            print(
                f"[WAREHOUSE] {WAREHOUSE_NAMES[code]} — отсутствуют в каталоге: "
                f"{summary.missing_from_catalog[code]}, прежнее наличие обнуляется: "
                f"{summary.stale_zeroed[code]}"
            )
        print("[WAREHOUSE] Складских событий:", len(summary.events))
        print("[WAREHOUSE] Из них снижений положительного остатка:",
              sum(event.kind == DECREASE_EVENT for event in summary.events))
        for event in summary.events[:15]:
            print(f"  {WAREHOUSE_NAMES[event.warehouse_code]} | {event.name}: {event.before} -> {event.after} ({event.kind})")
        print("[WAREHOUSE] Событий общего отчёта:", len(global_summary.events))
        print("[WAREHOUSE] Для доставки уведомлений используется отдельный этап worker.")
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Разделение остатков по двум физическим складам ЕЦЗ")
    parser.add_argument("--list-stores", action="store_true", help="вывести названия и UUID складов (только GET)")
    parser.add_argument("--apply", action="store_true", help="сохранить оба снимка в тестовую PostgreSQL")
    args = parser.parse_args()
    if args.list_stores and args.apply:
        parser.error("--list-stores и --apply нельзя использовать одновременно")
    asyncio.run(main(list_stores=args.list_stores, apply=args.apply))
