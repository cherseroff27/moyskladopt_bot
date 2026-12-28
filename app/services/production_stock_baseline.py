"""D5.2 database boundary: only initialize empty stock tables; never deliver events."""
from __future__ import annotations

import time

from app.db.production_safety import assert_runtime_connection, assert_runtime_url
from app.core.warehouse_identity import WAREHOUSE_IDS
from app.production_moysklad import MoyskladCheckError as BaselineError

CODES = tuple(WAREHOUSE_IDS)

# Remaining application tables must still be empty from clean D2 bootstrap.
STOCK_TABLES = (
    "stock_items", "stock_sync_state", "stock_warehouse_items", "stock_warehouse_sync_state",
)
PROTECTED_EMPTY = (
    "clients", "registration_decisions", "personal_stock_preferences",
    "purchase_history_lines", "purchase_history_sync_state", "supply_requests",
    "supply_request_history", "stock_subscriptions", "stock_notifications",
    "stock_events", "stock_warehouse_events", "stock_arrival_documents",
    "stock_arrival_events", "stock_arrival_items", "stock_arrival_notification_start",
    "stock_arrival_restock_windows", "stock_product_units",
)
MAX_SNAPSHOT_AGE = 120


def check_schema(connection, *, read_only):
    from app.db.schema_audit import inspect_schema
    assert_runtime_connection(connection)
    report = inspect_schema(connection)
    if not report["ok"] or report["read_only"] != ("on" if read_only else "off"):
        raise BaselineError("Схема или режим транзакции production-БД не подтверждены")


async def counts(connection, tables):
    from sqlalchemy import text
    # Fixed allowlist, never SQL identifiers supplied by API or user.
    if not set(tables) <= set(STOCK_TABLES + PROTECTED_EMPTY):
        raise BaselineError("Неизвестная таблица")
    return {name: await connection.scalar(text(f"SELECT count(*) FROM public.{name}")) for name in tables}


async def require_empty_tables(connection, *, include_stock):
    tables = PROTECTED_EMPTY + (STOCK_TABLES if include_stock else ())
    result = await counts(connection, tables)
    filled = [name for name, count in result.items() if count != 0]
    if filled:
        raise BaselineError(f"Начальный снимок запрещён: непустые таблицы {', '.join(filled)}")


async def verify_snapshot(connection, expected_items=None):
    """Check all rows, state and no events in the same transaction before commit."""
    from sqlalchemy import text
    await require_empty_tables(connection, include_stock=False)
    totals = await counts(connection, STOCK_TABLES)
    n = totals["stock_items"]
    if (n <= 0 or (expected_items is not None and n != expected_items)
            or totals["stock_sync_state"] != 1 or totals["stock_warehouse_sync_state"] != len(CODES)
            or totals["stock_warehouse_items"] != n * len(CODES)):
        raise BaselineError("Количество строк начального снимка не совпадает")

    state = (await connection.execute(text(
        "SELECT id, completed_runs, last_item_count, last_completed_at FROM public.stock_sync_state"
    ))).mappings().one()
    if (state["id"] != 1 or state["completed_runs"] != 1 or state["last_item_count"] != n
            or state["last_completed_at"] is None):
        raise BaselineError("Неверное состояние общего снимка")
    bad_global = await connection.scalar(text("""
        SELECT count(*) FROM public.stock_items
        WHERE free_on_hand <> greatest(stock - reserve, 0)
           OR last_seen_at <> :snapshot_at
    """), {"snapshot_at": state["last_completed_at"]})
    if bad_global:
        raise BaselineError("Неверные остатки/время общего снимка")
    states = (await connection.execute(text(
        "SELECT warehouse_code, completed_runs, last_item_count, last_completed_at "
        "FROM public.stock_warehouse_sync_state"
    ))).mappings().all()
    if {s["warehouse_code"] for s in states} != set(CODES):
        raise BaselineError("Неверный состав складских состояний")
    positive = {}
    for s in states:
        code = s["warehouse_code"]
        if s["completed_runs"] != 1 or s["last_item_count"] != n or s["last_completed_at"] is None:
            raise BaselineError("Неверное состояние складского снимка")
        actual = (await connection.execute(text("""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE free_on_hand > 0) AS positive,
                   count(*) FILTER (
                       WHERE free_on_hand <> greatest(stock - reserve, 0)
                          OR last_seen_at <> :snapshot_at
                   ) AS invalid
            FROM public.stock_warehouse_items WHERE warehouse_code = :code
        """), {"code": code, "snapshot_at": s["last_completed_at"]})).mappings().one()
        if actual["total"] != n or actual["invalid"]:
            raise BaselineError("Неверное количество/остатки/время строки склада")
        positive[code] = actual["positive"]
    return {"stock_items": n, "warehouse_items": n * len(CODES), "positive": positive,
            "completed_runs": 1, "events": 0, "notifications": 0}



async def verify_written_values(connection, catalog, quantities):
    """Compare every stored value with the just validated snapshot before commit."""
    from decimal import Decimal
    from sqlalchemy import text
    expected_global = {p.moysklad_id: (p.name, p.article, p.stock, p.reserve, p.free_on_hand) for p in catalog}
    actual_global = {
        row["moysklad_id"]: (row["name"], row["article"], row["stock"], row["reserve"], row["free_on_hand"])
        for row in (await connection.execute(text(
            "SELECT moysklad_id, name, article, stock, reserve, free_on_hand FROM public.stock_items"
        ))).mappings().all()
    }
    if expected_global != actual_global:
        raise BaselineError("Значения общего снимка в БД отличаются от API")
    zero = Decimal(0)
    expected_warehouse = {(p.moysklad_id, code): (zero, zero, zero) for p in catalog for code in CODES}
    for q in quantities:
        expected_warehouse[(q.moysklad_id, q.warehouse_code)] = (q.stock, q.reserve, q.free_on_hand)
    actual_warehouse = {
        (row["moysklad_id"], row["warehouse_code"]): (row["stock"], row["reserve"], row["free_on_hand"])
        for row in (await connection.execute(text(
            "SELECT moysklad_id, warehouse_code, stock, reserve, free_on_hand FROM public.stock_warehouse_items"
        ))).mappings().all()
    }
    if expected_warehouse != actual_warehouse:
        raise BaselineError("Значения складского снимка в БД отличаются от API")

async def read_status(engine, *, require_empty):
    from sqlalchemy import text
    assert_runtime_url(engine.url)
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout = '30s'"))
            await connection.run_sync(lambda conn: check_schema(conn, read_only=True))
            if require_empty:
                await require_empty_tables(connection, include_stock=True)
                return None
            return await verify_snapshot(connection)


async def write_initial(engine, snapshot, *, rollback):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.integrations.moysklad.stock import StockRow
    from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
    from app.services.stock_sync_service import LOCK_ID, sync_stock_snapshot
    from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot

    assert_runtime_url(engine.url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            conn = await session.connection()
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE"))
            await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
            await conn.execute(text("SET LOCAL statement_timeout = '120s'"))
            # Same advisory lock as both existing sync services; exclude concurrent
            # writes to the guarded tables, while still allowing web SELECTs.
            await conn.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": LOCK_ID})
            table_sql = ", ".join("public." + name for name in sorted(STOCK_TABLES + PROTECTED_EMPTY))
            await conn.execute(text(f"LOCK TABLE {table_sql} IN SHARE ROW EXCLUSIVE MODE"))
            await conn.run_sync(lambda connection: check_schema(connection, read_only=False))
            await require_empty_tables(conn, include_stock=True)
            if not 0 <= time.monotonic() - snapshot.fetched_at_monotonic <= MAX_SNAPSHOT_AGE:
                raise BaselineError("Снимок устарел до начала транзакции")
            catalog = [StockRow(p.moysklad_id, p.name, p.stock, p.reserve, p.article) for p in snapshot.products]
            quantities = [WarehouseQuantity(q.moysklad_id, q.warehouse_code, q.stock, q.reserve)
                          for q in snapshot.quantities]
            general = await sync_stock_snapshot(session, catalog, apply=True)
            warehouse = await sync_warehouse_snapshot(session, catalog, quantities, apply=True,
                                                       record_restock_windows=False)
            if (not general.first_snapshot or general.events or set(warehouse.first_warehouses) != set(CODES)
                    or warehouse.events):
                raise BaselineError("Начальный снимок попытался создать события")
            await session.flush()
            receipt = await verify_snapshot(conn, expected_items=len(catalog))
            await verify_written_values(conn, catalog, quantities)
            expected_positive = {
                code: sum(q.warehouse_code == code and q.free_on_hand > 0 for q in quantities) for code in CODES
            }
            if receipt["positive"] != expected_positive:
                raise BaselineError("Количество доступных товаров в БД отличается от снимка")
            if rollback:
                await session.rollback()
            # transaction context commits only upon successful completion; rehearsal
            # has explicitly rolled it back, and there are no external side effects.
    return receipt
