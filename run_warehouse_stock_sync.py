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
from app.integrations.moysklad.client import close_moysklad_http_client, get_moysklad_http_client
from app.integrations.moysklad.stock import fetch_full_stock
from app.integrations.moysklad.stock_current import fetch_current_values
from app.integrations.moysklad.stock_warehouse import (
    BYSTORE_PATH, EXPECTED_STORE_NAMES, fetch_pages, fetch_stores, fetch_balanced_warehouse_snapshot,
    id_from_meta, item_id_from_row,
    validate_store_mapping,
)
from app.models.stock_warehouse import WAREHOUSE_NAMES
from app.services.stock_arrival_notification_service import notification_schema_ready
from app.services.stock_sync_service import sync_stock_snapshot
from app.services.stock_missing_verification import verify_mass_stock_change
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


async def diagnose_reports(catalog, mapping: dict[str, str]) -> set[str]:
    """GET-only inspection of disagreements; no stock snapshot is written."""
    rows = await fetch_pages(BYSTORE_PATH, params={"stockMode": "all", "groupBy": "variant"})
    catalog_ids = {item.moysklad_id for item in catalog}
    extra = [row for row in rows if item_id_from_row(row) not in catalog_ids]
    print(f"[WAREHOUSE DIAG] Общий отчёт: {len(catalog)}; по складам: {len(rows)}; "
          f"отсутствуют в общем: {len(extra)}")
    for row in extra[:10]:
        item_id = item_id_from_row(row)
        kind = (row.get("meta") or {}).get("type")
        print(f"[WAREHOUSE DIAG] Товар {item_id}; тип={kind if kind in {'product', 'variant', 'bundle'} else 'unknown'}")
        print(f"[WAREHOUSE DIAG] Поля идентификаторов: assortmentId={bool(row.get('assortmentId'))}; "
              f"id={bool(row.get('id'))}; meta.href={bool((row.get('meta') or {}).get('href'))}")
        for part in row.get("stockByStore", []):
            try:
                store_id = id_from_meta(part.get("meta"), entity="store")
            except (TypeError, ValueError, AttributeError):
                print("[WAREHOUSE DIAG] Некорректная ссылка на склад")
                continue
            code = next((name for name, uuid in mapping.items() if uuid == store_id), None)
            if code:
                print(f"[WAREHOUSE DIAG] {code}: stock={str(part.get('stock'))[:40]}; "
                      f"reserve={str(part.get('reserve'))[:40]}")
        if kind in {"product", "variant", "bundle"}:
            try:
                response = await get_moysklad_http_client().get(
                    f"/api/remap/1.2/entity/{kind}/{item_id}", timeout=20.0,
                )
                print(f"[WAREHOUSE DIAG] Карточка МойСклад: HTTP={response.status_code}")
                if response.status_code == 200:
                    item = response.json()
                    print(f"[WAREHOUSE DIAG] archived={item.get('archived')}; "
                          f"имя={str(item.get('name'))[:120]!r}")
            except Exception as exc:
                # Do not print URLs, headers or response bodies containing credentials.
                print(f"[WAREHOUSE DIAG] Карточка МойСклад: {type(exc).__name__}")
    if len(extra) > 10:
        print(f"[WAREHOUSE DIAG] Остальные {len(extra) - 10} позиций не выводятся")
    print("[WAREHOUSE DIAG] Только чтение API и БД; сохранения и уведомлений не было")
    return {item_id_from_row(row) for row in rows}


async def diagnose_missing_catalog(catalog, bystore_ids: set[str]) -> None:
    """Explain the mass-disappearance guard using a read-only database transaction."""
    catalog_ids = {item.moysklad_id for item in catalog}
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout = '30s'"))
            state = (await connection.execute(text(
                "SELECT completed_runs, last_completed_at, last_item_count "
                "FROM stock_sync_state WHERE id = 1"
            ))).mappings().one_or_none()
            old = (await connection.execute(text(
                "SELECT moysklad_id, name, stock, reserve, free_on_hand, last_seen_at "
                "FROM stock_items"
            ))).mappings().all()
            warehouses = (await connection.execute(text(
                "SELECT moysklad_id, warehouse_code, free_on_hand FROM stock_warehouse_items"
            ))).mappings().all()
            assigned = set((await connection.execute(text(
                "SELECT DISTINCT item_id FROM product_business_assignments"
            ))).scalars().all())

    # This independent assortment endpoint includes archived products. It tells
    # us whether a disappeared stock row was archived or remains a live item.
    from app.integrations.moysklad.classification_catalog import fetch_classification_catalog
    try:
        assortment = {item.item_id: item for item in await fetch_classification_catalog()}
        print(f"[WAREHOUSE DIAG] Полный ассортимент МойСклад: {len(assortment)} товаров")
    except Exception as exc:
        # A failed independent report must not disguise the database comparison.
        # Do not print URLs or server responses containing sensitive data.
        assortment = None
        print(f"[WAREHOUSE DIAG] Полный ассортимент недоступен: {type(exc).__name__}")

    missing = [item for item in old if item["moysklad_id"] not in catalog_ids]
    absent_from_both = [item for item in missing if item["moysklad_id"] not in bystore_ids]
    positive = {item["moysklad_id"] for item in missing if item["free_on_hand"] > 0}
    warehouse_positive = {item["moysklad_id"] for item in warehouses if item["free_on_hand"] > 0}
    last_sync = state["last_completed_at"] if state else None
    last_seen = [item for item in missing if last_sync is not None and item["last_seen_at"] == last_sync]
    print(f"[WAREHOUSE DIAG] База: {len(old)} товаров; общий отчёт: {len(catalog_ids)}; "
          f"новых для базы: {len(catalog_ids - {item['moysklad_id'] for item in old})}")
    if state:
        print(f"[WAREHOUSE DIAG] Последний успешный снимок: {state['last_completed_at']}; "
              f"позиций: {state['last_item_count']}; запусков: {state['completed_runs']}")
    print(f"[WAREHOUSE DIAG] Ранее известные, отсутствующие в общем отчёте: {len(missing)}; "
          f"отсутствуют и в отчёте по складам: {len(absent_from_both)}")
    print(f"[WAREHOUSE DIAG] Среди отсутствующих: общий свободный остаток > 0: {len(positive)}; "
          f"хотя бы один из двух складов > 0: "
          f"{len({item['moysklad_id'] for item in missing} & warehouse_positive)}; "
          f"ручная классификация: {len({item['moysklad_id'] for item in missing} & assigned)}")
    if assortment is not None:
        for label, subset in (("все", missing),
                              ("с прежним положительным остатком", [item for item in missing if item["moysklad_id"] in positive])):
            archived = sum(assortment[item["moysklad_id"]].archived for item in subset
                           if item["moysklad_id"] in assortment)
            active = sum(not assortment[item["moysklad_id"]].archived for item in subset
                         if item["moysklad_id"] in assortment)
            print(f"[WAREHOUSE DIAG] Полный ассортимент МойСклад, отсутствующие {label}: "
                  f"активны={active}; архивированы={archived}; нет в ассортименте={len(subset) - active - archived}")
    if last_sync is not None:
        print(f"[WAREHOUSE DIAG] Из отсутствующих видели в последнем успешном снимке: {len(last_seen)}; "
              f"не видели в нём: {len(missing) - len(last_seen)}")
    # Show a small, stable sample for human inspection. Do not fetch or expose client data.
    examples = sorted(missing, key=lambda item: (
        item["moysklad_id"] not in positive,
        item["last_seen_at"] != last_sync,
        item["moysklad_id"],
    ))[:10]
    for item in examples:
        product = assortment.get(item["moysklad_id"]) if assortment is not None else None
        status = ("неизвестно" if assortment is None else "нет в ассортименте") if product is None else (
            "архив" if product.archived else "активен")
        print(f"[WAREHOUSE DIAG] Пример: {item['moysklad_id']}; "
              f"свободно={item['free_on_hand']}; ассортимент={status}; видел={item['last_seen_at']}; "
              f"товар={item['name'][:80]!r}")
    print("[WAREHOUSE DIAG] База открывалась только для чтения; изменений и уведомлений не было")


async def diagnose_short_stock(catalog) -> None:
    """Independently inspect missing IDs via the compact current stock report."""
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            old = (await connection.execute(text(
                "SELECT moysklad_id, free_on_hand FROM stock_items"
            ))).mappings().all()
    detailed_ids = {row.moysklad_id for row in catalog}
    missing = {row["moysklad_id"] for row in old} - detailed_ids
    former_positive = {row["moysklad_id"] for row in old
                       if row["moysklad_id"] in missing and row["free_on_hand"] > 0}

    for stock_type in ("stock", "reserve"):
        try:
            values = await fetch_current_values(stock_type)
            matched = missing & values.keys()
            positive_matched = former_positive & values.keys()
            nonzero = {item_id for item_id in matched if values[item_id] != 0}
            print(f"[WAREHOUSE DIAG] Краткий отчёт {stock_type}, include=zeroLines: "
                  f"строк={len(values)}; пропавших найдено={len(matched)}/{len(missing)}; "
                  f"из них ненулевых={len(nonzero)}; "
                  f"с прежним положительным остатком найдено={len(positive_matched)}/{len(former_positive)}; "
                  f"из них сейчас ненулевых={len(nonzero & former_positive)}")
        except Exception as exc:
            response = getattr(exc, "response", None)
            print(f"[WAREHOUSE DIAG] Краткий отчёт {stock_type} недоступен: "
                  f"{type(exc).__name__}; HTTP={getattr(response, 'status_code', None)}")
    print("[WAREHOUSE DIAG] Краткие отчёты: только HTTP GET; записи и уведомлений не было")


async def main(*, list_stores: bool, apply: bool, diagnose: bool = False) -> None:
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
        if diagnose:
            bystore_ids = await diagnose_reports(catalog, mapping)
            await diagnose_missing_catalog(catalog, bystore_ids)
            await diagnose_short_stock(catalog)
            return
        catalog, quantities, reconciled = await fetch_balanced_warehouse_snapshot(mapping, catalog)
        if reconciled:
            print(f"[WAREHOUSE] Дополнено нулевых общих остатков из полного отчёта по складам: {reconciled}")
        print(f"[WAREHOUSE] Товарных позиций в каталоге: {len(catalog)}")
        print(f"[WAREHOUSE] Строк с данными по выбранным складам: {len(quantities)}")
        for code in WAREHOUSE_NAMES:
            count = sum(1 for q in quantities if q.warehouse_code == code and q.free_on_hand > 0)
            print(f"[WAREHOUSE] {WAREHOUSE_NAMES[code]} — товаров с положительным остатком: {count}")

        verification = await verify_mass_stock_change(engine, {item.moysklad_id for item in catalog})
        if verification.verified_ids:
            print(f"[WAREHOUSE] Проверено исчезновение товаров: {verification.missing_count}; "
                  f"краткий отчёт подтвердил ноль: {verification.confirmed_zero}; "
                  f"архивированы: {verification.archived}; уже были нулевыми: {verification.unchanged_zero}")

        async with async_session_factory() as session:
            async with session.begin():
                global_summary = await sync_stock_snapshot(
                    session, catalog, apply=apply, verified_missing_ids=verification.verified_ids,
                )
                track_restock = apply and await notification_schema_ready(session)
                summary = await sync_warehouse_snapshot(
                    session, catalog, quantities, apply=apply, record_restock_windows=track_restock,
                )

        print("[WAREHOUSE] Режим:", "СОХРАНЕНИЕ В ТЕСТОВУЮ БД" if apply else "ПРОСМОТР (без записи)")
        print("[WAREHOUSE] Первый снимок складов:", ", ".join(summary.first_warehouses) or "нет")
        if global_summary.events_rebased or summary.events_rebased_warehouses:
            print("[WAREHOUSE] После долгого перерыва остатки обновляются без событий "
                  "поступления и снижения; следующие циклы вернут обычные уведомления")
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
    parser.add_argument("--diagnose", action="store_true", help="сравнить два отчёта (только чтение)")
    args = parser.parse_args()
    if sum((args.list_stores, args.apply, args.diagnose)) > 1:
        parser.error("--list-stores, --apply и --diagnose нельзя совмещать")
    asyncio.run(main(list_stores=args.list_stores, apply=args.apply, diagnose=args.diagnose))
