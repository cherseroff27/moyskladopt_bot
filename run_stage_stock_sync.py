"""GET-only warehouse synchronization into ONE verified local staging database.

This command never imports the test-only CLI, starts polling, or sends Telegram.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from dotenv import dotenv_values

from app.db.safety import ALLOWED_HOSTS, TEST_DB_PORT
from run_production_transfer_rehearsal import ISOLATED_DB_RE
from run_stock_worker import MAIN_STORE_ID, SAMPLE_STORE_ID

ROOT = Path(__file__).resolve().parent


def stage_receipt(stage_db: str, *, root: Path = ROOT) -> dict:
    if not ISOLATED_DB_RE.fullmatch(stage_db) or not stage_db.startswith("ecz_stage_"):
        raise ValueError("Укажите имя созданной проверочной БД ecz_stage_...")
    path = root / "backups" / "stages" / (stage_db + ".json")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if (receipt.get("database") != stage_db or receipt.get("status") != "staging_only_no_services"
            or receipt.get("format") != 1 or not isinstance(receipt.get("after"), dict)):
        raise ValueError("Нет подтверждённого отчёта о создании проверочной БД")
    return receipt


def select_stage(stage_db: str, *, root: Path = ROOT) -> dict:
    """Set all connection inputs before importing app settings; no network."""
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Запустите команду отдельным процессом до загрузки настроек")
    receipt = stage_receipt(stage_db, root=root)
    values = dotenv_values(root / ".env")
    if not values.get("DB_USER") or not values.get("DB_PASSWORD") or not values.get("MOYSKLAD_TOKEN"):
        raise ValueError("Для чтения МойСклад и локальной БД нужны настройки в .env")
    os.environ.update(DB_HOST="localhost", DB_PORT=str(TEST_DB_PORT), DB_NAME=stage_db,
                      DB_USER=values["DB_USER"], DB_PASSWORD=values["DB_PASSWORD"],
                      MOYSKLAD_TOKEN=values["MOYSKLAD_TOKEN"])
    os.environ.pop("BOT_TOKEN", None)
    return receipt


async def run(stage_db: str, receipt: dict, *, apply: bool) -> None:
    from sqlalchemy import func, select, text
    from app.core.config import settings
    from app.db.database import async_session_factory, engine
    from app.db.schema_audit import inspect_schema
    from app.integrations.moysklad.client import close_moysklad_http_client
    from app.integrations.moysklad.stock import fetch_full_stock
    from app.integrations.moysklad.stock_warehouse import (
        fetch_stores, fetch_balanced_warehouse_snapshot, validate_store_mapping,
    )
    from app.models.product_classification import ProductBusinessAssignment, ProductClassificationHistory
    from app.models.stock_warehouse import WarehouseStockEvent
    from app.services.stock_arrival_notification_service import notification_schema_ready
    from app.services.stock_sync_service import sync_stock_snapshot
    from app.services.stock_missing_verification import verify_mass_stock_change
    from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot
    try:
        url = engine.url
        if (url.database != stage_db or url.host not in ALLOWED_HOSTS or url.port != TEST_DB_PORT
                or settings.DB_NAME != stage_db):
            raise RuntimeError("Запрещено подключение: ожидалась только локальная проверочная БД")
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                actual = await conn.scalar(text("SELECT current_database()"))
                if actual != stage_db:
                    raise RuntimeError("PostgreSQL подтвердил другую базу")
                audit = await conn.run_sync(inspect_schema)
                if not audit["ok"]:
                    raise RuntimeError("Схема проверочной базы отличается от моделей")
                assignments = await conn.scalar(select(func.count()).select_from(ProductBusinessAssignment))
                history = await conn.scalar(select(func.count()).select_from(ProductClassificationHistory))
                expected = receipt["after"]
                if (assignments != expected["product_business_assignments"]
                        or history != expected["product_classification_history"]):
                    raise RuntimeError("Классификация проверочной базы изменилась; синхронизация отменена")
        print(f"[STAGE SYNC] Проверена БД {stage_db}; назначений {assignments}; история {history}", flush=True)
        if not apply:
            print("[STAGE SYNC] Режим проверки: запросов в МойСклад и изменений не было", flush=True)
            return
        stores = await fetch_stores()
        mapping = validate_store_mapping(stores, {"main": MAIN_STORE_ID, "sample": SAMPLE_STORE_ID})
        catalog = await fetch_full_stock()
        catalog, quantities, reconciled = await fetch_balanced_warehouse_snapshot(mapping, catalog)
        if reconciled:
            print(f"[STAGE SYNC] Проверено нулевых общих остатков по складам: {reconciled}", flush=True)
        verification = await verify_mass_stock_change(engine, {item.moysklad_id for item in catalog})
        if verification.verified_ids:
            print(f"[STAGE SYNC] Подтверждено исчезнувших товаров: {verification.missing_count}; "
                  f"нулевых: {verification.confirmed_zero}; архивных: {verification.archived}; "
                  f"уже нулевых: {verification.unchanged_zero}", flush=True)
        async with async_session_factory() as session:
            async with session.begin():
                if await session.scalar(text("SELECT current_database()")) != stage_db:
                    raise RuntimeError("Запись в другую базу запрещена")
                global_summary = await sync_stock_snapshot(
                    session, catalog, apply=True, verified_missing_ids=verification.verified_ids,
                )
                track = await notification_schema_ready(session)
                summary = await sync_warehouse_snapshot(session, catalog, quantities,
                                                        apply=True, record_restock_windows=track)
                if (await session.scalar(select(func.count()).select_from(ProductBusinessAssignment)) != assignments
                        or await session.scalar(select(func.count()).select_from(ProductClassificationHistory)) != history):
                    raise RuntimeError("Классификация изменилась во время синхронизации; транзакция отменена")
                await session.flush()
                cursor = await session.scalar(select(func.coalesce(func.max(WarehouseStockEvent.id), 0)))
        print(f"[STAGE SYNC] Каталог остатков: {len(catalog)}; строк складов: {len(quantities)}", flush=True)
        if global_summary.events_rebased or summary.events_rebased_warehouses:
            print("[STAGE SYNC] Долгий перерыв: этот снимок обновил базу без складских событий", flush=True)
        print(f"[STAGE SYNC] Складских событий: {len(summary.events)}; исчезли из каталога: {global_summary.missing_from_report}", flush=True)
        print(f"[STAGE SYNC] Максимальный ID событий после снимка: {cursor}", flush=True)
        print("[STAGE SYNC] Это только проверочный порог; для рабочего запуска он будет рассчитан заново", flush=True)
        print("[STAGE SYNC] Записано только в проверочную БД; уведомления не готовились и не отправлялись", flush=True)
    finally:
        await close_moysklad_http_client()
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-db", required=True, help="Имя ecz_stage_... из отчёта о создании")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="Только проверить БД, без МойСклад и записи")
    action.add_argument("--apply", action="store_true", help="Получить остатки из МойСклад и записать в проверочную БД")
    args = parser.parse_args(argv)
    receipt = select_stage(args.stage_db)
    asyncio.run(run(args.stage_db, receipt, apply=args.apply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
