"""Атомарное сохранение двух физических складов и событий по каждому из них."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.moysklad.stock import StockRow
from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
from app.models.stock_arrival import StockArrivalRestockWindow
from app.models.stock_warehouse import (
    RESTOCK_EVENT, WAREHOUSE_CODES, WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState,
)
from app.services.low_stock_policy import DECREASE_EVENT
from app.services.stock_event_baseline import recent_event_baseline

LOCK_ID = 2026103101  # Тот же lock, что у старого синхронизатора.
ZERO = Decimal("0")
STOCK_FRESHNESS = timedelta(minutes=30)


@dataclass(frozen=True)
class WarehouseEventInfo:
    moysklad_id: str
    warehouse_code: str
    name: str
    kind: str
    before: Decimal
    after: Decimal


@dataclass(frozen=True)
class WarehouseSyncSummary:
    items_per_warehouse: int
    first_warehouses: tuple[str, ...]
    events: list[WarehouseEventInfo]
    missing_from_catalog: dict[str, int] = field(default_factory=dict)
    stale_zeroed: dict[str, int] = field(default_factory=dict)
    events_rebased_warehouses: tuple[str, ...] = ()


async def sync_warehouse_snapshot(
    session: AsyncSession,
    catalog: list[StockRow],
    quantities: list[WarehouseQuantity],
    *,
    apply: bool,
    record_restock_windows: bool = False,
) -> WarehouseSyncSummary:
    """Вызывается внутри транзакции ПОСЛЕ sync_stock_snapshot.

    Отсутствующая запись склада в полном отчёте = нулевой остаток.
    На ПЕРВОЙ синхронизации каждого склада события не создаются.
    """
    catalog_by_id = {item.moysklad_id: item for item in catalog}
    if not catalog or len(catalog_by_id) != len(catalog):
        raise ValueError("Каталог пуст или содержит дубли")

    sparse: dict[tuple[str, str], WarehouseQuantity] = {}
    for item in quantities:
        if item.warehouse_code not in WAREHOUSE_CODES or item.moysklad_id not in catalog_by_id:
            raise ValueError("В отчёте неизвестный товар или склад")
        key = (item.moysklad_id, item.warehouse_code)
        if key in sparse:
            raise ValueError("Дубликат товар/склад")
        sparse[key] = item

    if apply:
        await session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": LOCK_ID})

    previous_rows = (await session.scalars(select(WarehouseStockItem))).all()
    previous = {(r.moysklad_id, r.warehouse_code): r for r in previous_rows}
    states = {state.warehouse_code: state for state in (await session.scalars(select(WarehouseStockSyncState))).all()}
    first = tuple(code for code in WAREHOUSE_CODES if code not in states or states[code].completed_runs == 0)
    events: list[WarehouseEventInfo] = []
    missing_from_catalog = {code: 0 for code in WAREHOUSE_CODES}
    stale_zeroed = {code: 0 for code in WAREHOUSE_CODES}
    now = datetime.now(timezone.utc)
    rebased = tuple(code for code in WAREHOUSE_CODES if code not in first and not recent_event_baseline(
        states[code].completed_runs, getattr(states[code], "last_completed_at", None), now,
    ))

    for product_id, product in catalog_by_id.items():
        for code in WAREHOUSE_CODES:
            current = sparse.get((product_id, code))
            stock = current.stock if current else ZERO
            reserve = current.reserve if current else ZERO
            after = current.free_on_hand if current else ZERO
            before_item = previous.get((product_id, code))
            before = Decimal(before_item.free_on_hand) if before_item is not None else ZERO
            if code not in first and code not in rebased:
                if before <= 0 < after:
                    events.append(WarehouseEventInfo(product_id, code, product.name, RESTOCK_EVENT, before, after))
                elif after > before > 0:
                    events.append(WarehouseEventInfo(product_id, code, product.name, "availability_increased", before, after))
                elif before > after > 0:
                    events.append(WarehouseEventInfo(product_id, code, product.name, DECREASE_EVENT, before, after))
            if apply:
                row = before_item
                if row is None:
                    row = WarehouseStockItem(moysklad_id=product_id, warehouse_code=code)
                    session.add(row)
                row.stock = stock
                row.reserve = reserve
                row.free_on_hand = after
                row.last_seen_at = now

    # В отличие от нулевой строки склада, отсутствующий в КАТАЛОГЕ
    # товар вообще не попадает в основной цикл выше. Старые строки
    # складов поэтому требуется обнулить отдельно.
    # Это допустимо только после полной валидации обоих API-отчётов.
    for (product_id, code), row in previous.items():
        if product_id in catalog_by_id:
            continue
        missing_from_catalog[code] += 1
        if Decimal(row.free_on_hand) != ZERO:
            stale_zeroed[code] += 1
        if apply and (row.stock != ZERO or row.reserve != ZERO or row.free_on_hand != ZERO):
            row.stock = ZERO
            row.reserve = ZERO
            row.free_on_hand = ZERO
            # Не обновляем last_seen_at: товар отсутствует в отчёте.

    if apply:
        # FK на stock_items: ранее в этой же транзакции вызывается sync_stock_snapshot.
        await session.flush()
        restock_windows = []
        for event in events:
            record = WarehouseStockEvent(
                moysklad_id=event.moysklad_id,
                warehouse_code=event.warehouse_code,
                event_type=event.kind,
                quantity_before=event.before,
                quantity_after=event.after,
                detected_at=now,
            )
            session.add(record)
            if record_restock_windows and event.kind == RESTOCK_EVENT:
                previous_snapshot = states[event.warehouse_code].last_completed_at
                if previous_snapshot is not None:
                    restock_windows.append((record, previous_snapshot))
        if restock_windows:
            await session.flush()
            session.add_all([StockArrivalRestockWindow(event_id=event.id, previous_snapshot_at=previous_snapshot)
                             for event, previous_snapshot in restock_windows])
        for code in WAREHOUSE_CODES:
            state = states.get(code)
            if state is None:
                state = WarehouseStockSyncState(warehouse_code=code, completed_runs=0, last_item_count=0)
                session.add(state)
            state.completed_runs += 1
            state.last_item_count = len(catalog)
            state.last_completed_at = now

    return WarehouseSyncSummary(len(catalog), first, events, missing_from_catalog, stale_zeroed, rebased)
