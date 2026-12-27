"""Read-only inline search over the bot's already synchronized local catalogue."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time

from sqlalchemy import select

from app.db.database import async_session_factory
from app.models.stock import StockItem
from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockSyncState
from app.services.inline_ranker import ProductRanker
from app.services.personal_stock_service import STOCK_FRESHNESS
from app.services.stock_subscription_service import (
    get_warehouse_quantities, require_active_client, warehouse_snapshot_ready,
)
from app.services.stock_units_service import get_unit_labels

INDEX_TTL = 45
PAGE_SIZE = 15
_index: ProductRanker | None = None
_expires = 0.0
_index_lock = asyncio.Lock()


@dataclass(frozen=True)
class InlineItem:
    item_id: str
    name: str
    article: str | None
    unit: str | None
    quantities: dict[str, Decimal]


@dataclass(frozen=True)
class InlinePage:
    items: tuple[InlineItem, ...]
    next_offset: str = ""
    stock_fresh: bool = False


async def _current_index(session) -> ProductRanker:
    global _index, _expires
    if _index is not None and time.monotonic() < _expires:
        return _index
    async with _index_lock:
        if _index is not None and time.monotonic() < _expires:
            return _index
        rows = (await session.execute(select(StockItem.moysklad_id, StockItem.name, StockItem.article))).all()
        built = await asyncio.to_thread(ProductRanker, rows)
        _index, _expires = built, time.monotonic() + INDEX_TTL
        return built


async def load_inline_page(telegram_id: int, raw_query: str, *, offset: str = "") -> InlinePage:
    if not isinstance(raw_query, str) or len(raw_query) > 80:
        return InlinePage(())
    if offset and (not offset.isascii() or not offset.isdecimal() or int(offset) > 500):
        return InlinePage(())
    position = int(offset or "0")
    async with async_session_factory() as session:
        await require_active_client(session, telegram_id)
        if len(raw_query.strip()) < 2 or not await warehouse_snapshot_ready(session):
            return InlinePage(())
        index = await _current_index(session)
        ids, has_next = await asyncio.to_thread(index.search, raw_query, PAGE_SIZE, position)
        if not ids:
            return InlinePage(())
        # Re-read the selected products: a concurrent stock sync may have removed one.
        current = (await session.scalars(select(StockItem).where(StockItem.moysklad_id.in_(ids)))).all()
        by_id = {row.moysklad_id: row for row in current}
        shown = [pid for pid in ids if pid in by_id]
        quantities = await get_warehouse_quantities(session, shown)
        units = await get_unit_labels(session, shown)
        states = (await session.scalars(select(WarehouseStockSyncState))).all()
        dates = {state.warehouse_code: state.last_completed_at for state in states}
        now = datetime.now(timezone.utc)
        fresh = all(dates.get(code) and timedelta(0) <= now - dates[code] <= STOCK_FRESHNESS
                    for code in WAREHOUSE_CODES)
        items = tuple(InlineItem(pid, by_id[pid].name, by_id[pid].article, units.get(pid),
                                 {code: quantities.get((pid, code), Decimal(0)) for code in WAREHOUSE_CODES})
                      for pid in shown)
        return InlinePage(items, str(position + PAGE_SIZE) if has_next else "", bool(fresh))
