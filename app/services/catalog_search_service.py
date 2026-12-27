"""Страница локального поиска: доступ клиента, товары, остатки и единицы измерения."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.db.database import async_session_factory
from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockSyncState
from app.services.stock_subscription_service import (
    clean_search_term, find_items, get_warehouse_quantities,
    require_active_client, warehouse_snapshot_ready,
)
from app.services.stock_units_service import get_unit_labels

SEARCH_PAGE_SIZE = 5
MAX_SEARCH_PAGE = 200


@dataclass(frozen=True)
class SearchItem:
    item_id: str
    name: str
    unit: str | None
    quantities: dict[str, Decimal]


@dataclass(frozen=True)
class SearchWarehouseSnapshot:
    warehouse_code: str
    last_completed_at: datetime | None


@dataclass(frozen=True)
class CatalogSearchPage:
    query: str
    page: int
    snapshot_ready: bool
    items: tuple[SearchItem, ...] = ()
    has_next: bool = False
    sync_states: tuple[SearchWarehouseSnapshot, ...] = ()


async def load_catalog_search(telegram_id: int, query: str, *, page: int = 1) -> CatalogSearchPage:
    query = clean_search_term(query)
    if not isinstance(page, int) or not 1 <= page <= MAX_SEARCH_PAGE:
        raise ValueError("Недопустимая страница поиска")
    async with async_session_factory() as session:
        await require_active_client(session, telegram_id)
        if not await warehouse_snapshot_ready(session):
            return CatalogSearchPage(query, page, snapshot_ready=False)
        # Шестая позиция проверяет наличие следующей страницы и не попадает в выдачу.
        entries = await find_items(session, query, limit=SEARCH_PAGE_SIZE + 1,
                                  offset=(page - 1) * SEARCH_PAGE_SIZE)
        visible = entries[:SEARCH_PAGE_SIZE]
        ids = [item.moysklad_id for item in visible]
        quantities = await get_warehouse_quantities(session, ids)
        units = await get_unit_labels(session, ids)
        states = tuple(SearchWarehouseSnapshot(row.warehouse_code, row.last_completed_at)
                       for row in (await session.scalars(select(WarehouseStockSyncState))).all())
        items = tuple(SearchItem(
            item.moysklad_id, item.name, units.get(item.moysklad_id),
            {code: quantities.get((item.moysklad_id, code), Decimal(0)) for code in WAREHOUSE_CODES},
        ) for item in visible)
        # Возвращаем значения, которые можно читать после закрытия сессии, без ORM-запросов.
        return CatalogSearchPage(query, page, True, items,
                                 len(entries) > SEARCH_PAGE_SIZE and page < MAX_SEARCH_PAGE, states)
