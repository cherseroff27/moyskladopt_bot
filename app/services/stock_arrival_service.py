"""Сверка сохранённых поступлений с полным ответом МойСклад за период."""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import and_, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.integrations.moysklad.stock_arrivals import ArrivalDocument
from app.models.stock_arrival import StockArrivalDocument, StockArrivalItem

# Общая блокировка для создания таблиц и записи снимков поступлений.
STOCK_ARRIVAL_LOCK = 2026111312


@dataclass
class SyncResult:
    added: int = 0
    changed: int = 0
    unchanged: int = 0
    inactive: int = 0


async def save_arrival_snapshot(
    session: AsyncSession, documents: list[ArrivalDocument], start: datetime, end: datetime,
) -> SyncResult:
    """Вызывать в транзакции под STOCK_ARRIVAL_LOCK после полного чтения API."""
    incoming = {(doc.kind, doc.document_id): doc for doc in documents}
    if len(incoming) != len(documents):
        raise ValueError("В снимке повторяется UUID документа одного типа")
    if start >= end or any(not start <= doc.moment < end for doc in documents):
        raise ValueError("Документ вне окна синхронизации")

    model = StockArrivalDocument
    in_window = and_(model.moment_msk >= start, model.moment_msk < end)
    scope = or_(in_window, tuple_(model.kind, model.document_id).in_(list(incoming))) if incoming else in_window
    stored = (await session.scalars(select(model).where(scope).options(selectinload(model.items)))).all()
    existing = {(doc.kind, doc.document_id): doc for doc in stored}
    summary = SyncResult()
    now = datetime.now(timezone.utc)

    for key, data in incoming.items():
        doc = existing.get(key)
        incoming_items = {(item.kind, item.item_id): item for item in data.items}
        if len(incoming_items) != len(data.items):
            raise ValueError("В документе повторяется сгруппированная позиция")
        if doc is None:
            doc = model(kind=data.kind, document_id=data.document_id, first_seen_at=now, items=[])
            session.add(doc)
            summary.added += 1
        else:
            before = {(item.item_kind, item.item_id): (item.name, item.quantity) for item in doc.items}
            after = {key: (item.name, item.quantity) for key, item in incoming_items.items()}
            if (doc.number, doc.moment_msk, doc.warehouse_code, doc.active, before) == (
                data.number, data.moment, data.warehouse_code, True, after,
            ):
                summary.unchanged += 1
                continue
            summary.changed += 1

        doc.number = data.number
        doc.moment_msk = data.moment
        doc.warehouse_code = data.warehouse_code
        doc.active = True
        previous = {(item.item_kind, item.item_id): item for item in doc.items}
        doc.items[:] = [item for key, item in previous.items() if key in incoming_items]
        for item_key, item in incoming_items.items():
            row = previous.get(item_key)
            if row is None:
                row = StockArrivalItem(item_kind=item.kind, item_id=item.item_id)
                doc.items.append(row)
            row.name = item.name
            row.quantity = item.quantity

    for key, doc in existing.items():
        if key not in incoming and doc.active:
            doc.active = False
            summary.inactive += 1

    return summary
