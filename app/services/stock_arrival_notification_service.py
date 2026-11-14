"""Связывает документы поступления с адресной очередью складских событий."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.stock_arrival import (
    StockArrivalDocument, StockArrivalEvent, StockArrivalItem,
    StockArrivalNotificationStart, StockArrivalRestockWindow,
)
from app.models.stock_warehouse import (
    DOCUMENT_ARRIVAL_EVENT, RESTOCK_EVENT, WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState,
)
from app.services.purchase_history_service import MSK
from app.services.stock_arrival_service import STOCK_ARRIVAL_LOCK
from app.services.stock_units_service import get_unit_labels
from app.services.stock_warehouse_sync_service import STOCK_FRESHNESS


async def notification_schema_ready(session: AsyncSession) -> bool:
    names = ("stock_arrival_events", "stock_arrival_notification_start", "stock_arrival_restock_windows")
    tables_exist = await session.scalar(text(
        "SELECT bool_and(to_regclass('public.' || name) IS NOT NULL) "
        "FROM unnest(CAST(:names AS text[])) AS names(name)"
    ), {"names": list(names)})
    return bool(tables_exist and await session.get(StockArrivalNotificationStart, 1) is not None)


def document_matches(item, document):
    return and_(item.kind == document.kind, item.document_id == document.document_id)


def item_matches(item, link):
    return and_(document_matches(item, link), item.item_kind == link.item_kind, item.item_id == link.item_id)


def active_arrival(event, *, now: datetime, cutoff: datetime):
    link, document, item = StockArrivalEvent, StockArrivalDocument, StockArrivalItem
    return exists().where(
        link.event_id == event.id, document_matches(link, document), item_matches(item, link), document.active,
        document.moment_msk.between(cutoff.astimezone(MSK).replace(tzinfo=None),
                                    now.astimezone(MSK).replace(tzinfo=None)),
    )


async def prepare_arrival_events(
    session: AsyncSession, *, now: datetime, cutoff: datetime, min_event_id: int,
) -> tuple[int, int]:
    """Использует один event_id на позицию документа и совпавшее возвращение в наличие."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": STOCK_ARRIVAL_LOCK})
    start = await session.get(StockArrivalNotificationStart, 1)
    if start is None:
        raise RuntimeError("Не задана точка отсчёта для уведомлений о поступлениях")
    lower = max(start.started_at, cutoff)
    document, item, link = StockArrivalDocument, StockArrivalItem, StockArrivalEvent
    stock, state, event = WarehouseStockItem, WarehouseStockSyncState, WarehouseStockEvent
    candidates = (await session.execute(
        select(document, item, stock)
        .select_from(document)
        .join(item, document_matches(item, document))
        .join(stock, and_(stock.moysklad_id == item.item_id, stock.warehouse_code == document.warehouse_code))
        .join(state, state.warehouse_code == stock.warehouse_code)
        .where(
            document.active, document.first_seen_at.between(lower, now),
            document.moment_msk.between(lower.astimezone(MSK).replace(tzinfo=None),
                                        now.astimezone(MSK).replace(tzinfo=None)),
            stock.free_on_hand > 0, state.completed_runs > 0,
            state.last_completed_at.between(now - STOCK_FRESHNESS, now),
            state.last_completed_at >= document.first_seen_at,
            stock.last_seen_at >= state.last_completed_at,
            ~exists().where(item_matches(item, link)),
        )
        .order_by(document.moment_msk, document.kind, document.document_id, item.item_kind, item.item_id)
    )).all()
    if not candidates:
        return 0, 0

    restocks = (await session.execute(
        select(event, StockArrivalRestockWindow.previous_snapshot_at)
        .join(StockArrivalRestockWindow, StockArrivalRestockWindow.event_id == event.id)
        .where(
            event.event_type == RESTOCK_EVENT, event.id > min_event_id,
            event.detected_at.between(lower, now),
            ~exists().where(link.event_id == event.id),
        )
        .order_by(event.detected_at, event.id)
    )).all()
    by_product = {}
    for record, previous in restocks:
        by_product.setdefault((record.moysklad_id, record.warehouse_code), []).append((record, previous))

    created = merged = 0
    claimed = set()
    links = []
    for doc, position, snapshot in candidates:
        moment = doc.moment_msk.replace(tzinfo=MSK)
        pair = (position.item_id, doc.warehouse_code)
        record = next((row for row, previous in by_product.get(pair, ())
                       if row.id not in claimed and previous < moment <= row.detected_at), None)
        if record is None:
            record = event(
                moysklad_id=position.item_id, warehouse_code=doc.warehouse_code,
                event_type=DOCUMENT_ARRIVAL_EVENT,
                quantity_before=snapshot.free_on_hand, quantity_after=snapshot.free_on_hand,
                detected_at=doc.first_seen_at,
            )
            session.add(record)
            created += 1
        else:
            claimed.add(record.id)
            merged += 1
        links.append((doc, position, record))

    await session.flush()
    session.add_all([
        link(kind=doc.kind, document_id=doc.document_id, item_kind=position.item_kind,
             item_id=position.item_id, event_id=record.id)
        for doc, position, record in links
    ])
    await session.flush()
    return created, merged


@dataclass(frozen=True)
class ArrivalDetails:
    kind: str
    number: str
    moment_msk: datetime
    quantity: Decimal
    unit: str | None
    checked_at: datetime
    item_id: str
    free_on_hand: Decimal


async def arrival_details(
    session: AsyncSession, event: WarehouseStockEvent, *, now: datetime, cutoff: datetime,
) -> ArrivalDetails | None:
    document, item, link = StockArrivalDocument, StockArrivalItem, StockArrivalEvent
    stock, state = WarehouseStockItem, WarehouseStockSyncState
    row = (await session.execute(
        select(document, item.quantity, state.last_completed_at, stock.free_on_hand)
        .select_from(link)
        .join(document, document_matches(link, document))
        .join(item, item_matches(item, link))
        .join(stock, and_(stock.moysklad_id == item.item_id, stock.warehouse_code == document.warehouse_code))
        .join(state, state.warehouse_code == stock.warehouse_code)
        .where(
            link.event_id == event.id, document.active, document.warehouse_code == event.warehouse_code,
            link.item_id == event.moysklad_id, stock.free_on_hand > 0,
            document.moment_msk.between(cutoff.astimezone(MSK).replace(tzinfo=None),
                                        now.astimezone(MSK).replace(tzinfo=None)),
            state.completed_runs > 0, state.last_completed_at.between(now - STOCK_FRESHNESS, now),
            state.last_completed_at >= document.first_seen_at,
            stock.last_seen_at >= state.last_completed_at,
        )
    )).one_or_none()
    if row is None:
        return None
    doc, quantity, checked_at, free_on_hand = row
    units = await get_unit_labels(session, [event.moysklad_id])
    return ArrivalDetails(doc.kind, doc.number, doc.moment_msk, quantity, units.get(event.moysklad_id),
                          checked_at, event.moysklad_id, free_on_hand)
