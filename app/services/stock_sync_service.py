"""Атомарное применение полного снимка остатков к PostgreSQL."""
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.moysklad.stock import StockRow
from app.models.stock import StockEvent, StockItem, StockSyncState
from app.services.stock_detection import AvailabilityEvent, detect_availability_events
from app.services.stock_event_baseline import recent_event_baseline

LOCK_ID = 2026103101
ZERO = Decimal("0")
MASS_MISSING_LIMIT = 20
MASS_MISSING_FRACTION = 0.05


@dataclass(frozen=True)
class StockSyncSummary:
    items: int
    first_snapshot: bool
    events: list[AvailabilityEvent]
    missing_from_report: int = 0
    stale_zeroed: int = 0
    events_rebased: bool = False


def mass_disappearance_ids(old_items, incoming_ids: set[str], state) -> set[str]:
    """Guard abrupt losses from the last successful snapshot, not historical rows.

    A disappeared item stays in stock_items for subscriptions and event history.
    Its last_seen_at is deliberately left at the last real observation, so it
    must not count as a fresh loss during every subsequent sync.
    """
    missing = {item.moysklad_id: item for item in old_items
               if item.moysklad_id not in incoming_ids}
    if state is not None and state.last_completed_at is not None and state.last_item_count > 0:
        recently_missing = {uid for uid, item in missing.items()
                            if item.last_seen_at == state.last_completed_at}
        denominator = state.last_item_count
    else:
        recently_missing = set(missing)
        denominator = len(old_items)
    if (len(recently_missing) >= MASS_MISSING_LIMIT
            and len(recently_missing) > denominator * MASS_MISSING_FRACTION):
        return recently_missing
    return set()


async def sync_stock_snapshot(
    session: AsyncSession,
    rows: list[StockRow],
    *,
    apply: bool,
    verified_missing_ids: frozenset[str] = frozenset(),
) -> StockSyncSummary:
    """Вызывается внутри session.begin(); commit остаётся на вызывающей стороне.

    В PostgreSQL применяем advisory lock. Он исключает параллельную запись
    двумя экземплярами этого синхронизатора. Не запускайте параллельные
    загрузки API: снимки разных запусков могут различаться по времени.
    """
    if not rows:
        raise ValueError("Нельзя сохранить пустой снимок")
    ids = [row.moysklad_id for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("Повторяющиеся UUID в снимке")

    if apply:
        await session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": LOCK_ID})

    state = await session.get(StockSyncState, 1)
    old_items = (await session.scalars(select(StockItem))).all()
    old_by_id = {item.moysklad_id: item for item in old_items}
    previous = {item.moysklad_id: Decimal(item.free_on_hand) for item in old_items}
    first_snapshot = state is None or state.completed_runs == 0
    now = datetime.now(timezone.utc)
    fresh_baseline = state is not None and recent_event_baseline(
        state.completed_runs, state.last_completed_at, now,
    )
    events_rebased = not first_snapshot and not fresh_baseline
    events = detect_availability_events(rows, previous, has_baseline=fresh_baseline)
    incoming_ids = set(ids)
    missing_ids = set(old_by_id) - incoming_ids

    # Защита от массового обнуления, если выдача вдруг изменила состав.
    # Пагинацию и meta.size также проверяет fetch_full_stock().
    guarded = mass_disappearance_ids(old_items, incoming_ids, state)
    if guarded and not guarded.issubset(verified_missing_ids):
        raise ValueError(
            f"Отчёт потерял {len(guarded)} товаров из последнего успешного снимка. "
            "Массовое обнуление запрещено: проверьте фильтры, архив и полноту API."
        )

    stale_zeroed = sum(
        1 for product_id in missing_ids
        if Decimal(old_by_id[product_id].free_on_hand) != 0
    )
    if not apply:
        return StockSyncSummary(len(rows), first_snapshot, events, len(missing_ids), stale_zeroed, events_rebased)

    for row in rows:
        item = old_by_id.get(row.moysklad_id)
        if item is None:
            item = StockItem(moysklad_id=row.moysklad_id)
            session.add(item)
        item.name = row.name
        item.article = row.article
        item.stock = row.stock
        item.reserve = row.reserve
        item.free_on_hand = row.free_on_hand
        item.last_seen_at = now

    # Позиции, пропавшие из успешно скачанного ПОЛНОГО отчёта,
    # не могут оставаться доступными. Не удаляем строку: она нужна
    # для истории событий, подписок и для корректного 0 -> >0 в будущем.
    # last_seen_at НЕ изменяем — время последнего реального наблюдения
    # остаётся доступно для диагностики.
    for product_id in missing_ids:
        item = old_by_id[product_id]
        if item.stock != 0 or item.reserve != 0 or item.free_on_hand != 0:
            item.stock = ZERO
            item.reserve = ZERO
            item.free_on_hand = ZERO

    # Требуется flush: новые товары должны существовать до записи событий с FK.
    await session.flush()
    for event in events:
        session.add(StockEvent(
            moysklad_id=event.moysklad_id,
            event_type=event.kind,
            quantity_before=event.before,
            quantity_after=event.after,
        ))

    if state is None:
        state = StockSyncState(id=1, completed_runs=0, last_item_count=0)
        session.add(state)
    state.completed_runs += 1
    state.last_completed_at = now
    state.last_item_count = len(rows)

    # Снижение или исчезновение наличия НЕ создаёт событий поступления.
    return StockSyncSummary(len(rows), first_snapshot, events, len(missing_ids), stale_zeroed, events_rebased)
