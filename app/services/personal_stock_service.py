"""Настройки и подбор персональных уведомлений по свежим складским событиям."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.personal_stock_preference import PersonalStockPreference
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import DOCUMENT_ARRIVAL_EVENT, RESTOCK_EVENT, WarehouseStockEvent
from app.services.stock_arrival_notification_service import active_arrival
from app.services.stock_warehouse_sync_service import STOCK_FRESHNESS
from app.services.purchase_profile_service import CatalogItem, PurchaseProfileAccessError, Recommendation, load_catalog
from app.services.manual_business_selection import load_manual_business_profile

INTERVAL_LABELS = {24: "Не чаще раза в сутки", 72: "Не чаще раза в 3 дня"}
PROFILE_LIMIT = 20
DEMO_EVENT_TYPE = "personal_demo"


async def save_preference(
    session: AsyncSession, client_id: int, interval: int | None,
) -> PersonalStockPreference:
    if interval is not None and interval not in INTERVAL_LABELS:
        raise ValueError("Выберите доступную частоту уведомлений")
    # Сериализуем выбор клиента с резервированием отправки.
    await session.execute(insert(PersonalStockPreference).values(client_id=client_id, interval_hours=24)
                          .on_conflict_do_nothing(index_elements=[PersonalStockPreference.client_id]))
    pref = await session.get(PersonalStockPreference, client_id, with_for_update=True)
    if interval is None:
        pref.enabled_since = None
    else:
        pref.interval_hours = interval
        if pref.enabled_since is None:
            pref.enabled_since = datetime.now(timezone.utc)
    return pref


def may_contact(pref: PersonalStockPreference, event_time: datetime, now: datetime) -> bool:
    return (
        pref.enabled_since is not None and pref.enabled_since <= event_time
        and (pref.last_contact_at is None or now >= pref.last_contact_at + timedelta(hours=pref.interval_hours))
    )


def fresh_stock(product: CatalogItem, code: str, stamps: dict[str, datetime], now: datetime) -> bool:
    stamp = stamps.get(code)
    return stamp is not None and timedelta(0) <= now - stamp <= STOCK_FRESHNESS and product.stocks.get(code, 0) > 0


def manual_subscription(client_id, event):
    return exists().where(
        StockSubscription.client_id == client_id,
        StockSubscription.moysklad_id == event.moysklad_id,
        StockSubscription.warehouse_code == event.warehouse_code,
    )


@dataclass(frozen=True)
class PersonalCandidate:
    event_id: int
    client_id: int
    product_name: str
    warehouse_code: str
    reason: str


async def personal_candidates(
    session: AsyncSession, allowed_ids: frozenset[int], *, min_event_id: int,
    now: datetime, cutoff: datetime, demo_event_id: int | None = None, arrivals_enabled: bool = False,
) -> list[PersonalCandidate]:
    event = WarehouseStockEvent
    pref = PersonalStockPreference
    job = StockNotification
    eligible_clients = (await session.scalars(
        select(pref).join(Client, Client.id == pref.client_id).where(
            Client.registration_status == "active", Client.telegram_id.in_(allowed_ids),
            pref.enabled_since.is_not(None),
            ~exists().where(job.client_id == pref.client_id, job.source == "personal",
                            job.status.in_(("pending", "sending"))),
        ).order_by(pref.client_id)
    )).all()
    if not eligible_clients:
        return []
    if demo_event_id is None:
        event_filter = and_(event.event_type == RESTOCK_EVENT, event.quantity_before <= 0)
        if arrivals_enabled:
            event_filter = or_(event_filter, and_(event.event_type == DOCUMENT_ARRIVAL_EVENT,
                                                  active_arrival(event, now=now, cutoff=cutoff)))
    else:
        event_filter = and_(event.event_type == DEMO_EVENT_TYPE, event.id == demo_event_id, event.quantity_before <= 0)
    events = (await session.scalars(
        select(event).where(
            event.id > min_event_id, event.detected_at >= cutoff, event.detected_at <= now,
            event_filter, event.quantity_after > 0,
        ).order_by(event.detected_at.desc(), event.id.desc())
    )).all()
    if not events:
        return []
    catalog, stamps = await load_catalog(session)
    events = [row for row in events if row.moysklad_id in catalog
              and fresh_stock(catalog[row.moysklad_id], row.warehouse_code, stamps, now)]
    if not events:
        return []
    result = []
    for preference in eligible_clients:
        matching = (await session.scalars(select(event.id).where(
            event.id.in_([row.id for row in events]),
            ~manual_subscription(preference.client_id, event),
            ~exists().where(job.client_id == preference.client_id, job.event_id == event.id),
        ))).all()
        remaining = set(matching)
        by_product = {}
        for row in events:
            if row.id in remaining and may_contact(preference, row.detected_at, now):
                by_product.setdefault(row.moysklad_id, row)
        if not by_product:
            continue
        try:
            profile = await load_manual_business_profile(session, preference.client_id,
                                                         limit=PROFILE_LIMIT, candidate_ids=set(by_product),
                                                         catalog_snapshot=(catalog, stamps))
        except PurchaseProfileAccessError:
            continue
        recommendation = next((item for item in profile.recommendations if item.product.item_id in by_product), None)
        if recommendation is not None:
            match = by_product[recommendation.product.item_id]
            result.append(PersonalCandidate(match.id, preference.client_id, recommendation.product.name,
                                            match.warehouse_code, recommendation.reason))
    return result


async def enqueue_personal(
    session: AsyncSession, allowed_ids: frozenset[int], *, min_event_id: int,
    now: datetime, cutoff: datetime, demo_event_id: int | None = None, arrivals_enabled: bool = False,
) -> int:
    candidates = await personal_candidates(
        session, allowed_ids, min_event_id=min_event_id, now=now, cutoff=cutoff, demo_event_id=demo_event_id,
        arrivals_enabled=arrivals_enabled,
    )
    if not candidates:
        return 0
    stmt = insert(StockNotification).values([
        {"event_id": row.event_id, "client_id": row.client_id, "source": "personal"} for row in candidates
    ]).on_conflict_do_nothing().returning(StockNotification.id)
    return len((await session.scalars(stmt)).all())


async def current_personal_match(
    session: AsyncSession, client: Client, event: WarehouseStockEvent, now: datetime,
) -> Recommendation | None:
    if await session.scalar(select(manual_subscription(client.id, event))):
        return None
    profile = await load_manual_business_profile(session, client.id, limit=PROFILE_LIMIT,
                                                 candidate_ids={event.moysklad_id})
    return next((item for item in profile.recommendations if item.product.item_id == event.moysklad_id
                 and fresh_stock(item.product, event.warehouse_code, profile.warehouse_snapshots, now)), None)
