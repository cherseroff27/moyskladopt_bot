"""Подготовка и проверка предупреждений C2 для ручных подписок."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, case, exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.client import Client
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState
from app.services.low_stock_policy import DECREASE_EVENT, LOW_STOCK_DEMO, LowStockPolicy
from app.services.personal_stock_service import STOCK_FRESHNESS


def recent_low_stock_delivery(client_id, event, since: datetime, *, min_event_id: int = 0):
    prior_event = aliased(WarehouseStockEvent)
    prior_job = aliased(StockNotification)
    return exists().where(
        prior_job.client_id == client_id,
        prior_job.event_id == prior_event.id,
        prior_event.id > min_event_id,
        prior_job.source == "subscription",
        prior_job.status == "sent",
        prior_job.sent_at > since,
        prior_event.event_type == event.event_type,
        prior_event.moysklad_id == event.moysklad_id,
        prior_event.warehouse_code == event.warehouse_code,
    )


def low_stock_candidates(policy: LowStockPolicy, allowed_ids: frozenset[int], *,
                         now: datetime, cutoff: datetime, min_event_id: int, demo_event_id: int | None = None):
    event, sub, stock, state = WarehouseStockEvent, StockSubscription, WarehouseStockItem, WarehouseStockSyncState
    unit = func.lower(func.trim(StockUnit.unit_name))
    threshold = case(policy.limits_by_unit, value=unit, else_=policy.limit) if policy.limits_by_unit else policy.limit
    kind = DECREASE_EVENT if demo_event_id is None else LOW_STOCK_DEMO
    query = (
        select(event.id.label("event_id"), sub.client_id)
        .select_from(event)
        .join(sub, and_(sub.moysklad_id == event.moysklad_id, sub.warehouse_code == event.warehouse_code))
        .join(Client, Client.id == sub.client_id)
        .join(stock, and_(stock.moysklad_id == event.moysklad_id, stock.warehouse_code == event.warehouse_code))
        .join(state, state.warehouse_code == event.warehouse_code)
        .outerjoin(StockUnit, StockUnit.moysklad_id == event.moysklad_id)
        .where(
            Client.registration_status == "active", Client.telegram_id.in_(allowed_ids),
            sub.created_at <= event.detected_at,
            event.event_type == kind, event.id > min_event_id, event.detected_at.between(cutoff, now),
            event.quantity_after > 0, event.quantity_after <= threshold,
            event.quantity_after * 100 <= event.quantity_before * (100 - policy.drop_percent),
            stock.free_on_hand > 0, stock.free_on_hand <= event.quantity_after,
            state.completed_runs > 0, state.last_completed_at.between(now - STOCK_FRESHNESS, now),
            stock.last_seen_at >= state.last_completed_at,
            ~recent_low_stock_delivery(sub.client_id, event, event.detected_at - policy.cooldown,
                                       min_event_id=min_event_id),
        )
        .distinct(sub.client_id, event.moysklad_id, event.warehouse_code)
        .order_by(sub.client_id, event.moysklad_id, event.warehouse_code, event.detected_at.desc(), event.id.desc())
    )
    if demo_event_id is not None:
        query = query.where(event.id == demo_event_id)
    return query


async def enqueue_low_stock(session: AsyncSession, policy: LowStockPolicy, allowed_ids: frozenset[int], *,
                            now: datetime, cutoff: datetime, min_event_id: int,
                            demo_event_id: int | None = None) -> int:
    candidates = low_stock_candidates(policy, allowed_ids, now=now, cutoff=cutoff,
                                      min_event_id=min_event_id, demo_event_id=demo_event_id)
    stmt = (insert(StockNotification)
            .from_select(["event_id", "client_id"], candidates)
            .on_conflict_do_nothing(constraint="uq_stock_notification_event_client")
            .returning(StockNotification.id))
    return len((await session.scalars(stmt)).all())


@dataclass(frozen=True)
class LowStockDetails:
    item_id: str
    before: Decimal
    unit: str | None
    checked_at: datetime
    demo: bool


async def low_stock_details(session: AsyncSession, client_id: int, event: WarehouseStockEvent,
                            policy: LowStockPolicy, now: datetime, *, min_event_id: int = 0) -> tuple[Decimal, LowStockDetails] | None:
    # Сериализация предупреждений по подписке. Отписка использует ту же строку.
    subscription = await session.scalar(select(StockSubscription.id).where(
        StockSubscription.client_id == client_id,
        StockSubscription.moysklad_id == event.moysklad_id,
        StockSubscription.warehouse_code == event.warehouse_code,
        StockSubscription.created_at <= event.detected_at,
    ).with_for_update())
    if subscription is None:
        return None
    stock, state = WarehouseStockItem, WarehouseStockSyncState
    row = (await session.execute(select(stock.free_on_hand, state.last_completed_at, StockUnit.unit_name)
           .join(state, state.warehouse_code == stock.warehouse_code)
           .outerjoin(StockUnit, StockUnit.moysklad_id == stock.moysklad_id)
           .where(
               stock.moysklad_id == event.moysklad_id, stock.warehouse_code == event.warehouse_code,
               state.completed_runs > 0, state.last_completed_at.between(now - STOCK_FRESHNESS, now),
               stock.last_seen_at >= state.last_completed_at,
               stock.free_on_hand <= event.quantity_after,
               ~recent_low_stock_delivery(client_id, event, event.detected_at - policy.cooldown,
                                          min_event_id=min_event_id),
           ))).one_or_none()
    if row is None or not policy.qualifies(event.quantity_before, row.free_on_hand, row.unit_name):
        return None
    if not policy.qualifies(event.quantity_before, event.quantity_after, row.unit_name):
        return None
    return row.free_on_hand, LowStockDetails(
        event.moysklad_id, event.quantity_before, row.unit_name, row.last_completed_at,
        event.event_type == LOW_STOCK_DEMO,
    )
