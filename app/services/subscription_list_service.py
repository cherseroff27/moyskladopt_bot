"""Данные списка подписок клиента без Telegram-навигации и отправки сообщений."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.db.database import async_session_factory
from app.models.stock_warehouse import WarehouseStockSyncState
from app.services.stock_subscription_service import (
    LIST_LIMIT, get_warehouse_quantities, list_subscriptions, warehouse_snapshot_ready,
)
from app.services.stock_units_service import get_unit_labels

MAX_SUBSCRIPTION_PAGE = 200


@dataclass(frozen=True)
class SubscriptionListItem:
    item_id: str
    name: str
    warehouse_code: str
    quantity: Decimal
    unit: str | None


@dataclass(frozen=True)
class SubscriptionWarehouseSnapshot:
    warehouse_code: str
    last_completed_at: datetime | None


@dataclass(frozen=True)
class SubscriptionListPage:
    page: int
    items: tuple[SubscriptionListItem, ...]
    snapshot_ready: bool
    has_next: bool
    sync_states: tuple[SubscriptionWarehouseSnapshot, ...]


async def _read_page(telegram_id: int, page: int) -> SubscriptionListPage:
    async with async_session_factory() as session:
        # list_subscriptions проверяет активность клиента и ограничивает выборку его ID.
        entries = await list_subscriptions(session, telegram_id, page=page)
        ready = await warehouse_snapshot_ready(session)
        visible = entries[:LIST_LIMIT]
        ids = [item.moysklad_id for _, item in visible]
        quantities = await get_warehouse_quantities(session, ids) if ready else {}
        units = await get_unit_labels(session, ids)
        states = tuple(SubscriptionWarehouseSnapshot(row.warehouse_code, row.last_completed_at)
                       for row in (await session.scalars(select(WarehouseStockSyncState))).all())
        items = tuple(SubscriptionListItem(
            item.moysklad_id, item.name, sub.warehouse_code,
            quantities.get((item.moysklad_id, sub.warehouse_code), Decimal(0)), units.get(item.moysklad_id),
        ) for sub, item in visible)
        return SubscriptionListPage(page, items, ready,
                                    len(entries) > LIST_LIMIT and page < MAX_SUBSCRIPTION_PAGE, states)


async def load_subscription_page(telegram_id: int, *, page: int = 1) -> SubscriptionListPage:
    if not isinstance(page, int) or not 1 <= page <= MAX_SUBSCRIPTION_PAGE:
        raise ValueError("Номер страницы должен быть от 1 до 200")
    result = await _read_page(telegram_id, page)
    if not result.items and page > 1:
        # После удаления последней строки возвращаем начало списка: максимум две выборки.
        # Предыдущая сессия уже закрыта; доступ повторно проверяется для первой страницы.
        return await _read_page(telegram_id, 1)
    return result
