"""Подбор подписчиков, безопасная очередь и доставка складских уведомлений.

События появления товара и снижения его свободного остатка.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import and_, exists, false, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_arrival import StockArrivalEvent
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.personal_stock_preference import PersonalStockPreference
from app.models.stock_warehouse import (
    DOCUMENT_ARRIVAL_EVENT, RESTOCK_EVENT, WAREHOUSE_NAMES, WarehouseStockEvent, WarehouseStockItem,
    WarehouseStockSyncState,
)
from app.services.personal_stock_service import DEMO_EVENT_TYPE, current_personal_match, may_contact
from app.services.stock_arrival_notification_service import ArrivalDetails, active_arrival, arrival_details
from app.services.low_stock_notification_service import LowStockDetails, low_stock_details
from app.services.low_stock_policy import DECREASE_EVENT, LOW_STOCK_DEMO, LowStockPolicy
from app.services.stock_warehouse_sync_service import STOCK_FRESHNESS
from app.ui.client import app_link_rows
from app.ui.formatting import format_msk, format_quantity

quantity_text = format_quantity

logger = logging.getLogger(__name__)
EVENT_TTL_HOURS = 24
MAX_ATTEMPTS = 4
LEASE_SECONDS = 120


@dataclass(frozen=True)
class Delivery:
    notification_id: int
    token: str
    telegram_id: int
    product_name: str
    warehouse_code: str
    quantity: Decimal
    event_detected_at: datetime
    low_stock: LowStockDetails | None = None
    arrival: ArrivalDetails | None = None
    item_id: str | None = None


def format_stock_message(item: Delivery) -> str:
    """Без HTML/Markdown-парсинга: названия товаров остаются обычным текстом."""
    if item.warehouse_code not in WAREHOUSE_NAMES:
        raise ValueError("Неизвестный склад")
    if item.arrival is not None:
        return format_arrival_message(item.product_name, item.arrival)
    if item.low_stock is not None:
        details = item.low_stock
        unit = details.unit or "ед. учёта"
        label = "🧪 ТЕСТ ЕЦЗ · имитация снижения остатка\n\n" if details.demo else ""
        warehouse = WAREHOUSE_NAMES[item.warehouse_code]
        return (
            f"{label}⚠️ Остаток товара заметно снизился\n\n{item.product_name}\n📍 {warehouse}\n"
            f"Было: {format_quantity(details.before)} {unit}\n"
            f"Свободный остаток: {format_quantity(item.quantity)} {unit}\n"
            f"Проверено: {format_msk(details.checked_at)}\n\n"
            "Если товар нужен сейчас, проверьте наличие перед заказом. "
            "Если количества не хватает, оставьте заявку на следующую поставку."
        )
    return (
        "🔔 Товар снова в наличии!\n\n"
        f"{item.product_name}\n"
        f"📍 {WAREHOUSE_NAMES[item.warehouse_code]}\n"
        f"Свободный остаток: {format_quantity(item.quantity)} ед. учёта\n\n"
        "Для оформления заказа перейдите в приложение ЕЦЗ.\n"
        "Указанное наличие может измениться."
    )


def format_arrival_message(product_name: str, arrival: ArrivalDetails) -> str:
    if arrival.kind == "supply":
        heading, document = f"📦 Поступление: {WAREHOUSE_NAMES['main']}", "Приёмка"
    else:
        heading, document = f"📦 Пополнение: {WAREHOUSE_NAMES['sample']}", f"Перемещение из точки «{WAREHOUSE_NAMES['main']}»"
    unit = arrival.unit or "ед. учёта"
    return (
        f"{heading}\n\n{product_name}\n"
        f"{document} №{arrival.number} от {arrival.moment_msk:%d.%m.%Y %H:%M} МСК\n"
        f"По документу: {format_quantity(arrival.quantity)} {unit}\n"
        f"Свободный остаток по учёту: {format_quantity(arrival.free_on_hand)} {unit}\n"
        f"Остаток проверен: {format_msk(arrival.checked_at)}"
    )


def stock_action_keyboard(
    item_id: str, app_url: str | None, app_url_ios: str | None = None,
) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="📦 Открыть товар", callback_data=f"ux:litem:{item_id}")]]
    rows.extend(app_link_rows(app_url, app_url_ios))
    rows.append([InlineKeyboardButton(text="🛒 Заявка на следующую поставку", callback_data=f"rq:new:{item_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


low_stock_keyboard = stock_action_keyboard


async def enqueue_new_availability(
    session: AsyncSession, *, now: datetime | None = None, min_event_id: int = 0,
    arrivals_enabled: bool = False, allowed_ids: frozenset[int] | None = None,
    not_before: datetime | None = None,
) -> int:
    """Создаёт outbox для подписок, действовавших на момент появления или поступления.

    INSERT .. SELECT .. ON CONFLICT, поэтому повторный запуск не создаёт дублей.
    Ни 1-й снимок, ни события общего отчёта сюда не попадают.
    """
    if min_event_id < 0:
        raise ValueError("min_event_id не может быть отрицательным")
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=EVENT_TTL_HOURS)
    if not_before is not None:
        cutoff = max(cutoff, not_before)
    event = WarehouseStockEvent
    sub = StockSubscription
    client = Client
    kind = and_(event.event_type == RESTOCK_EVENT, event.quantity_before <= 0)
    if arrivals_enabled:
        kind = or_(kind, and_(event.event_type == DOCUMENT_ARRIVAL_EVENT,
                             active_arrival(event, now=now, cutoff=cutoff)))
    candidates = (
        select(event.id, client.id)
        .select_from(event)
        .join(sub, and_(sub.moysklad_id == event.moysklad_id,
                        sub.warehouse_code == event.warehouse_code))
        .join(client, client.id == sub.client_id)
        .where(
            kind,
            event.id > min_event_id,
            event.quantity_after > 0,
            event.detected_at >= cutoff,
            sub.created_at <= event.detected_at,
            client.registration_status == "active",
        )
    )
    if allowed_ids is not None:
        candidates = candidates.where(client.telegram_id.in_(allowed_ids))
    stmt = (
        pg_insert(StockNotification)
        .from_select(["event_id", "client_id"], candidates)
        .on_conflict_do_nothing(constraint="uq_stock_notification_event_client")
        .returning(StockNotification.id)
    )
    return len((await session.scalars(stmt)).all())


async def count_queue(session: AsyncSession) -> dict[str, int]:
    rows = (await session.execute(
        select(StockNotification.status, func.count(StockNotification.id))
        .group_by(StockNotification.status)
    )).all()
    return {status: int(count) for status, count in rows}


async def claim_delivery(
    session: AsyncSession,
    allowed_telegram_ids: frozenset[int],
    *,
    now: datetime | None = None,
    demo_notification_id: int | None = None,
    low_stock_demo_id: int | None = None,
    arrivals_enabled: bool = False,
    production_cutoff: tuple[int, datetime] | None = None,
) -> tuple[int, str] | None:
    """Не забирает задачи клиентов вне тестового allowlist.

    FOR UPDATE SKIP LOCKED + lease: два параллельных воркера не заберут одну
    запись одновременно. Коммит вызывающая сторона делает до HTTP-запроса.
    """
    if not allowed_telegram_ids:
        raise ValueError("Пустой список разрешённых Telegram ID")
    now = now or datetime.now(timezone.utc)
    non_repeating_event = exists().where(
        WarehouseStockEvent.id == StockNotification.event_id,
        WarehouseStockEvent.event_type.in_((DECREASE_EVENT, LOW_STOCK_DEMO, DOCUMENT_ARRIVAL_EVENT)),
    )
    if arrivals_enabled:
        non_repeating_event = or_(non_repeating_event, exists().where(StockArrivalEvent.event_id == StockNotification.event_id))
    if production_cutoff is not None:
        # A lost lease might mean Telegram accepted the message. Never retry it.
        non_repeating_event = True
    # У персонального сообщения с истёкшей блокировкой исход мог быть неизвестен.
    # У подписок сохраняем прежнее число попыток.
    cleanup = (
        update(StockNotification)
        .where(
            StockNotification.client_id.in_(
                select(Client.id).where(Client.telegram_id.in_(allowed_telegram_ids))
            ),
            StockNotification.status == "sending",
            StockNotification.locked_until < now,
            or_(StockNotification.attempts >= MAX_ATTEMPTS, StockNotification.source == "personal", non_repeating_event),
        )
        .values(
            status="skipped", lock_token=None, locked_until=None,
            last_error="Срок последней попытки истёк; требуется ручная проверка",
        )
    )
    if production_cutoff is not None:
        watermark, not_before = production_cutoff
        eligible = exists().where(
            WarehouseStockEvent.id == StockNotification.event_id,
            WarehouseStockEvent.id > watermark,
            WarehouseStockEvent.detected_at >= not_before,
            WarehouseStockEvent.event_type.in_((RESTOCK_EVENT, DECREASE_EVENT)),
        )
        cleanup = cleanup.where(eligible)
    target_demo_id = demo_notification_id if demo_notification_id is not None else low_stock_demo_id
    if target_demo_id is not None:
        cleanup = cleanup.where(StockNotification.id == target_demo_id)
    await session.execute(cleanup)
    ready = or_(
        and_(StockNotification.status.in_(("pending", "failed")), StockNotification.next_attempt_at <= now),
        and_(StockNotification.source == "subscription", false() if production_cutoff is not None else ~non_repeating_event, StockNotification.status == "sending",
             StockNotification.locked_until < now),
    )
    stmt = (
        select(StockNotification)
        .join(Client, Client.id == StockNotification.client_id)
        .where(
            Client.telegram_id.in_(allowed_telegram_ids),
            StockNotification.attempts < MAX_ATTEMPTS,
            ready,
        )
        .order_by(StockNotification.id)
        .limit(1)
        .with_for_update(of=StockNotification, skip_locked=True)
    )
    if production_cutoff is not None:
        stmt = stmt.where(eligible)
    if demo_notification_id is not None:
        stmt = stmt.where(
            StockNotification.id == demo_notification_id,
            StockNotification.source == "personal",
            exists().where(WarehouseStockEvent.id == StockNotification.event_id,
                           WarehouseStockEvent.event_type == DEMO_EVENT_TYPE),
        )
    elif low_stock_demo_id is not None:
        stmt = stmt.where(
            StockNotification.id == low_stock_demo_id,
            StockNotification.source == "subscription",
            exists().where(WarehouseStockEvent.id == StockNotification.event_id,
                           WarehouseStockEvent.event_type == LOW_STOCK_DEMO),
        )
    else:
        stmt = stmt.where(exists().where(
            WarehouseStockEvent.id == StockNotification.event_id,
            WarehouseStockEvent.event_type.not_in((DEMO_EVENT_TYPE, LOW_STOCK_DEMO)),
        ))
    record = (await session.scalars(stmt)).first()
    if record is None:
        return None
    token = str(uuid4())
    record.status = "sending"
    record.lock_token = token
    record.locked_until = now + timedelta(seconds=LEASE_SECONDS)
    record.attempts += 1
    return record.id, token


async def delivery_payload(
    session: AsyncSession,
    notification_id: int,
    token: str,
    *,
    now: datetime | None = None,
    min_event_id: int = 0,
    arrivals_enabled: bool = False,
) -> Delivery | None:
    """Перед отправкой проверяет подписку, событие и свежий снимок нужного склада."""
    now = now or datetime.now(timezone.utc)
    event = WarehouseStockEvent
    job = StockNotification
    snapshot = WarehouseStockItem
    sync = WarehouseStockSyncState
    query = (
        select(job, Client, StockItem, event, snapshot)
        .join(Client, Client.id == job.client_id)
        .join(event, event.id == job.event_id)
        .join(StockItem, StockItem.moysklad_id == event.moysklad_id)
        .join(snapshot, and_(snapshot.moysklad_id == event.moysklad_id,
                             snapshot.warehouse_code == event.warehouse_code))
        .join(sync, sync.warehouse_code == snapshot.warehouse_code)
        .where(
            job.id == notification_id,
            job.status == "sending",
            job.lock_token == token,
            sync.completed_runs > 0,
            sync.last_completed_at.between(now - STOCK_FRESHNESS, now),
            snapshot.last_seen_at >= sync.last_completed_at,
        )
    )
    row = (await session.execute(query)).first()
    if row is None:
        return None
    notification, client, product, event_row, warehouse = row
    subscribed = await session.scalar(
        select(StockSubscription.id).where(
            StockSubscription.client_id == client.id,
            StockSubscription.moysklad_id == event_row.moysklad_id,
            StockSubscription.warehouse_code == event_row.warehouse_code,
            StockSubscription.created_at <= event_row.detected_at,
        )
    )
    if (
        client.registration_status != "active"
        or (min_event_id > 0 and getattr(event_row, "id", 0) <= min_event_id)
        or subscribed is None
        or (event_row.event_type != RESTOCK_EVENT
            and not (arrivals_enabled and event_row.event_type == DOCUMENT_ARRIVAL_EVENT))
        or Decimal(warehouse.free_on_hand) <= 0
        or event_row.detected_at < now - timedelta(hours=EVENT_TTL_HOURS)
        or event_row.detected_at > now + timedelta(minutes=5)
    ):
        return None
    arrival = None
    if arrivals_enabled:
        arrival = await arrival_details(session, event_row, now=now, cutoff=now - timedelta(hours=EVENT_TTL_HOURS))
        if event_row.event_type == DOCUMENT_ARRIVAL_EVENT and arrival is None:
            return None
    return Delivery(
        notification_id=notification_id,
        token=token,
        telegram_id=client.telegram_id,
        product_name=product.name,
        warehouse_code=event_row.warehouse_code,
        quantity=Decimal(warehouse.free_on_hand),
        event_detected_at=event_row.detected_at,
        arrival=arrival,
        item_id=event_row.moysklad_id,
    )


async def mark_delivery(
    session: AsyncSession,
    notification_id: int,
    token: str,
    status: str,
    *,
    error: str | None = None,
    retry_after: int | None = None,
    now: datetime | None = None,
) -> bool:
    if status not in ("sent", "failed", "skipped"):
        raise ValueError("Недопустимый итог доставки")
    now = now or datetime.now(timezone.utc)
    job = await session.scalar(
        select(StockNotification)
        .where(StockNotification.id == notification_id, StockNotification.status == "sending",
               StockNotification.lock_token == token)
        .with_for_update()
    )
    if job is None:
        return False
    job.status = status
    job.lock_token = None
    job.locked_until = None
    job.last_error = str(error)[:300] if error else None
    if status == "sent":
        job.sent_at = now
    elif status == "failed":
        if job.attempts >= MAX_ATTEMPTS:
            job.status = "skipped"
            job.last_error = "Превышен лимит попыток. " + (job.last_error or "")[:260]
        else:
            delay = max(10, min(3600, int(retry_after))) if retry_after is not None else min(3600, 30 * (2 ** (job.attempts - 1)))
            job.next_attempt_at = now + timedelta(seconds=delay)
    return True


async def deliver_low_stock(
    bot, session_factory, notification_id: int, token: str, allowed_ids: frozenset[int], min_event_id: int,
    *, policy: LowStockPolicy, app_url: str | None = None, app_url_ios: str | None = None,
    demo: bool = False,
) -> str:
    async with session_factory.begin() as session:
        job = await session.get(StockNotification, notification_id, with_for_update=True)
        if job is None or job.status != "sending" or job.lock_token != token or job.source != "subscription":
            return "skipped"
        client = await session.get(Client, job.client_id, with_for_update=True)
        event = await session.get(WarehouseStockEvent, job.event_id)
        now = datetime.now(timezone.utc)
        if (
            client is None or client.registration_status != "active" or client.telegram_id not in allowed_ids
            or event is None or event.id <= min_event_id or job.locked_until <= now
            or event.event_type != (LOW_STOCK_DEMO if demo else DECREASE_EVENT)
            or not now - timedelta(hours=EVENT_TTL_HOURS) <= event.detected_at <= now
        ):
            await mark_delivery(session, notification_id, token, "skipped", error="Клиент или событие больше не актуальны")
            return "skipped"
        stock = await low_stock_details(session, client.id, event, policy, now, min_event_id=min_event_id)
        product = await session.get(StockItem, event.moysklad_id)
        if stock is None or product is None:
            await mark_delivery(session, notification_id, token, "skipped",
                                error="Подписка или остаток изменились либо ещё действует интервал предупреждения")
            return "skipped"
        quantity, details = stock
        payload = Delivery(job.id, token, client.telegram_id, product.name, event.warehouse_code,
                           quantity, event.detected_at, details)
        try:
            await bot.send_message(chat_id=payload.telegram_id, text=format_stock_message(payload), parse_mode=None,
                                   reply_markup=stock_action_keyboard(details.item_id, app_url, app_url_ios),
                                   request_timeout=10)
        except TelegramRetryAfter as exc:
            await mark_delivery(session, notification_id, token, "failed", error=type(exc).__name__,
                                retry_after=int(exc.retry_after))
            return job.status
        except (TelegramAPIError, TimeoutError, OSError) as exc:
            await mark_delivery(session, notification_id, token, "skipped", error=type(exc).__name__)
            return "skipped"
        await mark_delivery(session, notification_id, token, "sent")
        return "sent"


async def deliver_personal(
    bot, session_factory, notification_id: int, token: str, allowed_ids: frozenset[int], min_event_id: int,
    *, demo: bool = False, arrivals_enabled: bool = False,
    app_url: str | None = None, app_url_ios: str | None = None,
) -> str:
    """Резервируем интервал до запроса. Персональное сообщение с неизвестным исходом не повторяется."""
    async with session_factory.begin() as session:
        job = await session.get(StockNotification, notification_id)
        event = await session.get(WarehouseStockEvent, job.event_id) if job is not None else None
        pref = await session.get(PersonalStockPreference, job.client_id, with_for_update=True) if job is not None else None
        client = await session.get(Client, job.client_id, with_for_update=True) if job is not None else None
        now = datetime.now(timezone.utc)
        valid_kinds = (DEMO_EVENT_TYPE,) if demo else (RESTOCK_EVENT,)
        if arrivals_enabled and not demo:
            valid_kinds += (DOCUMENT_ARRIVAL_EVENT,)
        if (
            job is None or job.status != "sending" or job.lock_token != token or job.locked_until <= now
            or event is None or client is None or pref is None
            or client.registration_status != "active" or client.telegram_id not in allowed_ids
            or event.id <= min_event_id or event.event_type not in valid_kinds
            or (event.event_type != DOCUMENT_ARRIVAL_EVENT and event.quantity_before > 0) or event.quantity_after <= 0
            or not now - timedelta(hours=EVENT_TTL_HOURS) <= event.detected_at <= now
            or not may_contact(pref, event.detected_at, now)
        ):
            await mark_delivery(session, notification_id, token, "skipped",
                                error="Согласие, частота, клиент или событие больше не актуальны")
            return "skipped"
        if event.event_type == DOCUMENT_ARRIVAL_EVENT and await arrival_details(
            session, event, now=now, cutoff=now - timedelta(hours=EVENT_TTL_HOURS),
        ) is None:
            await mark_delivery(session, notification_id, token, "skipped", error="Поступление больше не актуально")
            return "skipped"
        match = await current_personal_match(session, client, event, now)
        if match is None:
            await mark_delivery(session, notification_id, token, "skipped",
                                error="Нет свежего остатка или товар больше не в подборке")
            return "skipped"
        pref.last_contact_at = now
        enabled_since = pref.enabled_since
        interval_hours = pref.interval_hours
        client_id = client.id

    async with session_factory.begin() as session:
        # Пока выполняется короткий запрос Telegram, изменение согласия ждёт эту блокировку.
        pref = await session.get(PersonalStockPreference, client_id, with_for_update=True)
        job = await session.get(StockNotification, notification_id, with_for_update=True)
        client = await session.get(Client, client_id, with_for_update=True)
        event = await session.get(WarehouseStockEvent, job.event_id) if job is not None else None
        now = datetime.now(timezone.utc)
        if (
            pref is None or pref.enabled_since != enabled_since or pref.interval_hours != interval_hours or client is None
            or client.registration_status != "active" or client.telegram_id not in allowed_ids
            or job is None or job.status != "sending" or job.lock_token != token or job.locked_until <= now
            or event is None or event.detected_at < now - timedelta(hours=EVENT_TTL_HOURS)
        ):
            await mark_delivery(session, notification_id, token, "skipped", error="Условия изменились перед отправкой")
            return "skipped"
        match = await current_personal_match(session, client, event, now)
        if match is None:
            await mark_delivery(session, notification_id, token, "skipped",
                                error="Нет свежего остатка или товар больше не в подборке")
            return "skipped"
        warehouse = WAREHOUSE_NAMES[event.warehouse_code]
        message = (
            f"⭐ Снова в наличии для вашего бизнеса\n\n{match.product.name}\n"
            f"📍 {warehouse}\n"
            f"Свободный остаток: {format_quantity(match.product.stocks[event.warehouse_code])} "
            f"{match.product.unit or 'ед. учёта'}\n\n{match.reason}"
        )
        if arrivals_enabled and not demo:
            arrival = await arrival_details(session, event, now=now, cutoff=now - timedelta(hours=EVENT_TTL_HOURS))
            if arrival is not None:
                message = f"{format_arrival_message(match.product.name, arrival)}\n\n{match.reason}"
            elif event.event_type == DOCUMENT_ARRIVAL_EVENT:
                await mark_delivery(session, notification_id, token, "skipped", error="Поступление больше не актуально")
                return "skipped"
        if demo:
            message = "🧪 ТЕСТ ЕЦЗ · имитация события наличия\n\n" + message
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Открыть товар", callback_data=f"ux:bitem:{event.moysklad_id}:1")],
            [InlineKeyboardButton(text="⚙️ Настроить уведомления", callback_data="ux:alert:open")],
            *app_link_rows(app_url, app_url_ios),
        ])
        try:
            await bot.send_message(chat_id=client.telegram_id, text=message, parse_mode=None,
                                   reply_markup=keyboard, request_timeout=10)
        except (TelegramAPIError, TimeoutError, OSError) as exc:
            await mark_delivery(session, notification_id, token, "skipped", error=type(exc).__name__)
            return "skipped"
        await mark_delivery(session, notification_id, token, "sent")
        return "sent"


async def deliver_one(
    bot, session_factory, allowed_telegram_ids: frozenset[int], *, min_event_id: int = 0,
    low_stock_policy: LowStockPolicy | None = None, app_url: str | None = None,
    app_url_ios: str | None = None, arrivals_enabled: bool = False,
    production_cutoff: tuple[int, datetime] | None = None,
) -> str | None:
    """Коммит заявки до обращения к Telegram; статус — отдельной транзакцией."""
    is_low_stock = False
    async with session_factory() as session:
        async with session.begin():
            kwargs = {"arrivals_enabled": arrivals_enabled}
            if production_cutoff is not None:
                if production_cutoff[0] != min_event_id:
                    raise ValueError("Несогласованная production-граница уведомлений")
                kwargs["production_cutoff"] = production_cutoff
            claimed = await claim_delivery(session, allowed_telegram_ids, **kwargs)
    if claimed is None:
        return None
    notification_id, token = claimed
    async with session_factory() as session:
        source = await session.scalar(select(StockNotification.source).where(
            StockNotification.id == notification_id, StockNotification.lock_token == token,
        ))
        if source == "subscription" and low_stock_policy is not None:
            is_low_stock = await session.scalar(select(WarehouseStockEvent.event_type)
                .join(StockNotification, StockNotification.event_id == WarehouseStockEvent.id)
                .where(StockNotification.id == notification_id)) == DECREASE_EVENT
        if source != "personal" and not is_low_stock:
            payload = await delivery_payload(
                session, notification_id, token, min_event_id=min_event_id, arrivals_enabled=arrivals_enabled,
            )
    if source == "personal":
        return await deliver_personal(
            bot, session_factory, notification_id, token, allowed_telegram_ids, min_event_id,
            arrivals_enabled=arrivals_enabled, app_url=app_url, app_url_ios=app_url_ios,
        )
    if is_low_stock and low_stock_policy is not None:
        return await deliver_low_stock(bot, session_factory, notification_id, token, allowed_telegram_ids,
                                       min_event_id, policy=low_stock_policy,
                                       app_url=app_url, app_url_ios=app_url_ios)
    if payload is None:
        result, error, wait = "skipped", "Клиент/подписка/остаток/событие больше не актуальны", None
    elif payload.telegram_id not in allowed_telegram_ids:
        # Защита даже от ошибочной конфигурации выборки SQL.
        result, error, wait = "skipped", "Telegram ID отсутствует в тестовом allowlist", None
    else:
        try:
            message = format_stock_message(payload)
            if payload.item_id:
                await bot.send_message(chat_id=payload.telegram_id, text=message, parse_mode=None,
                                       reply_markup=stock_action_keyboard(payload.item_id, app_url, app_url_ios),
                                       request_timeout=10)
            else:
                await bot.send_message(chat_id=payload.telegram_id, text=message)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            result, error, wait = "skipped", type(exc).__name__, None
        except TelegramRetryAfter as exc:
            result, error, wait = "failed", "TelegramRetryAfter", int(exc.retry_after)
        except Exception as exc:
            if production_cutoff is None:
                logger.exception("Telegram: не удалось доставить stock_notification=%s", notification_id)
            else:
                logger.warning("Telegram: неопределённый результат доставки (%s)", type(exc).__name__)
            result, error, wait = "skipped" if payload.arrival or production_cutoff is not None else "failed", type(exc).__name__, None
        else:
            result, error, wait = "sent", None, None
    async with session_factory() as session:
        async with session.begin():
            ok = await mark_delivery(session, notification_id, token, result, error=error, retry_after=wait)
    if not ok:
        logger.error("Lease изменился во время доставки уведомления №%s; возможен повтор", notification_id)
    return result
