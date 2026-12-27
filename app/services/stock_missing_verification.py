"""Read-only evidence for a large stock report change before any database write."""
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import text

from app.integrations.moysklad.classification_catalog import fetch_classification_catalog
from app.integrations.moysklad.stock_current import fetch_current_values
from app.services.stock_sync_service import mass_disappearance_ids

ZERO = Decimal(0)


@dataclass(frozen=True)
class MissingVerification:
    verified_ids: frozenset[str]
    missing_count: int = 0
    confirmed_zero: int = 0
    archived: int = 0
    unchanged_zero: int = 0


def assess_missing_items(old, old_warehouses, incoming_ids, assortment, stock, reserve):
    """Fail closed if a formerly visible item could still have stock."""
    by_id = {item.moysklad_id: item for item in old}
    warehouse_by_id = {}
    for row in old_warehouses:
        warehouse_by_id.setdefault(row.moysklad_id, []).append(row)
    missing = by_id.keys() - incoming_ids
    confirmed_zero = archived = unchanged_zero = 0
    for uid in missing:
        product = assortment.get(uid)
        if product is None:
            raise ValueError(f"Товар {uid} отсутствует в полном ассортименте; снимок отклонён")
        physical = stock.get(uid)
        reserved = reserve.get(uid)
        if (physical is not None and physical != ZERO) or (reserved is not None and reserved != ZERO):
            raise ValueError(f"Товар {uid} отсутствует в подробном отчёте, но есть в кратком; снимок отклонён")
        if product.archived:
            archived += 1
        elif physical is not None:
            confirmed_zero += 1
        elif (by_id[uid].stock == ZERO and by_id[uid].reserve == ZERO
              and by_id[uid].free_on_hand == ZERO
              and all(row.stock == ZERO and row.reserve == ZERO and row.free_on_hand == ZERO
                      for row in warehouse_by_id.get(uid, []))):
            # There is no positive old value to erase for this unreported item.
            unchanged_zero += 1
        else:
            raise ValueError(f"Активный товар {uid} не подтверждён кратким отчётом; снимок отклонён")
    return len(missing), confirmed_zero, archived, unchanged_zero


async def verify_mass_stock_change(engine, incoming_ids: set[str]) -> MissingVerification:
    """Only called by the complete two-warehouse synchronization path."""
    async with engine.connect() as connection:
        async with connection.begin():
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(text("SET LOCAL statement_timeout = '30s'"))
            old = [SimpleNamespace(**row) for row in (await connection.execute(text(
                "SELECT moysklad_id, stock, reserve, free_on_hand, last_seen_at FROM stock_items"
            ))).mappings().all()]
            old_warehouses = [SimpleNamespace(**row) for row in (await connection.execute(text(
                "SELECT moysklad_id, stock, reserve, free_on_hand FROM stock_warehouse_items"
            ))).mappings().all()]
            row = (await connection.execute(text(
                "SELECT last_completed_at, last_item_count FROM stock_sync_state WHERE id = 1"
            ))).mappings().one_or_none()
            state = SimpleNamespace(**row) if row is not None else None
    required = mass_disappearance_ids(old, incoming_ids, state)
    if not required:
        return MissingVerification(frozenset())
    assortment = {item.item_id: item for item in await fetch_classification_catalog()}
    current_stock = await fetch_current_values("stock")
    current_reserve = await fetch_current_values("reserve")
    missing_count, confirmed_zero, archived, unchanged_zero = assess_missing_items(
        old, old_warehouses, incoming_ids, assortment, current_stock, current_reserve,
    )
    return MissingVerification(frozenset(required), missing_count, confirmed_zero, archived, unchanged_zero)
