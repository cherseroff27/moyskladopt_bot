"""Подбор подписчиков, безопасная очередь и доставка складских уведомлений.

Только события склада 'became_available' (0 -> положительный остаток).
Первый снимок склада не формирует событий. Доставка: at-least-once.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.personal_stock_preference import PersonalStockPreference
from app.models.stock_warehouse import (
    WAREHOUSE_NAMES, WarehouseStockEvent, WarehouseStockItem,
)
from app.services.personal_stock_service import DEMO_EVENT_TYPE, current_personal_match, may_contact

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


def quantity_text(value: Decimal) -> str:
    """Формат без лишних нулей, десятичный разделитель — запятая."""
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def format_stock_message(item: Delivery) -> str:
    """Без HTML/Markdown-парсинга: названия товаров остаются обычным текстом."""
    if item.warehouse_code not in WAREHOUSE_NAMES:
        raise ValueError("Неизвестный склад")
    return (
        "🔔 Товар снова в наличии!\n\n"
        f"{item.product_name}\n"
        f"📍 {WAREHOUSE_NAMES[item.warehouse_code]}\n"
        f"Свободный остаток: {quantity_text(item.quantity)} ед. учёта\n\n"
        "Для оформления заказа перейдите в приложение ЕЦЗ.\n"
        "Указанное наличие может измениться."
    )


async def enqueue_new_availability(
    session: AsyncSession, *, now: datetime | None = None, min_event_id: int = 0
) -> int:
    """Создаёт outbox только для подписок, действовавших на момент события.

    INSERT .. SELECT .. ON CONFLICT, поэтому повторный запуск не создаёт дублей.
    Ни 1-й снимок, ни события общего отчёта сюда не попадают.
    """
    if min_event_id < 0:
        raise ValueError("min_event_id не может быть отрицательным")
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=EVENT_TTL_HOURS)
    event = WarehouseStockEvent
    sub = StockSubscription
    client = Client
    candidates = (
        select(event.id, client.id)
        .select_from(event)
        .join(sub, and_(sub.moysklad_id == event.moysklad_id,
                        sub.warehouse_code == event.warehouse_code))
        .join(client, client.id == sub.client_id)
        .where(
            event.event_type == "became_available",
            event.id > min_event_id,
            event.quantity_before <= 0,
            event.quantity_after > 0,
            event.detected_at >= cutoff,
            sub.created_at <= event.detected_at,
            client.registration_status == "active",
        )
    )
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
) -> tuple[int, str] | None:
    """Не забирает задачи клиентов вне тестового allowlist.

    FOR UPDATE SKIP LOCKED + lease: два параллельных воркера не заберут одну
    запись одновременно. Коммит вызывающая сторона делает до HTTP-запроса.
    """
    if not allowed_telegram_ids:
        raise ValueError("Пустой список разрешённых Telegram ID")
    now = now or datetime.now(timezone.utc)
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
            or_(StockNotification.attempts >= MAX_ATTEMPTS, StockNotification.source == "personal"),
        )
        .values(
            status="skipped", lock_token=None, locked_until=None,
            last_error="Срок последней попытки истёк; требуется ручная проверка",
        )
    )
    if demo_notification_id is not None:
        cleanup = cleanup.where(StockNotification.id == demo_notification_id)
    await session.execute(cleanup)
    ready = or_(
        and_(StockNotification.status.in_(("pending", "failed")), StockNotification.next_attempt_at <= now),
        and_(StockNotification.source == "subscription", StockNotification.status == "sending",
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
    if demo_notification_id is not None:
        stmt = stmt.where(
            StockNotification.id == demo_notification_id,
            StockNotification.source == "personal",
            exists().where(WarehouseStockEvent.id == StockNotification.event_id,
                           WarehouseStockEvent.event_type == DEMO_EVENT_TYPE),
        )
    else:
        stmt = stmt.where(exists().where(
            WarehouseStockEvent.id == StockNotification.event_id,
            WarehouseStockEvent.event_type != DEMO_EVENT_TYPE,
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
) -> Delivery | None:
    """Повторно проверяет подписку, активный статус, остаток и свежесть события."""
    now = now or datetime.now(timezone.utc)
    event = WarehouseStockEvent
    job = StockNotification
    snapshot = WarehouseStockItem
    query = (
        select(job, Client, StockItem, event, snapshot)
        .join(Client, Client.id == job.client_id)
        .join(event, event.id == job.event_id)
        .join(StockItem, StockItem.moysklad_id == event.moysklad_id)
        .join(snapshot, and_(snapshot.moysklad_id == event.moysklad_id,
                             snapshot.warehouse_code == event.warehouse_code))
        .where(job.id == notification_id, job.status == "sending", job.lock_token == token)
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
        or event_row.event_type != "became_available"
        or Decimal(warehouse.free_on_hand) <= 0
        or event_row.detected_at < now - timedelta(hours=EVENT_TTL_HOURS)
        or event_row.detected_at > now + timedelta(minutes=5)
    ):
        return None
    return Delivery(
        notification_id=notification_id,
        token=token,
        telegram_id=client.telegram_id,
        product_name=product.name,
        warehouse_code=event_row.warehouse_code,
        quantity=Decimal(warehouse.free_on_hand),
        event_detected_at=event_row.detected_at,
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


async def deliver_personal(
    bot, session_factory, notification_id: int, token: str, allowed_ids: frozenset[int], min_event_id: int,
    *, demo: bool = False,
) -> str:
    """Резервируем интервал до запроса. Персональное сообщение с неизвестным исходом не повторяется."""
    async with session_factory.begin() as session:
        job = await session.get(StockNotification, notification_id)
        event = await session.get(WarehouseStockEvent, job.event_id) if job is not None else None
        pref = await session.get(PersonalStockPreference, job.client_id, with_for_update=True) if job is not None else None
        client = await session.get(Client, job.client_id, with_for_update=True) if job is not None else None
        now = datetime.now(timezone.utc)
        if (
            job is None or job.status != "sending" or job.lock_token != token or job.locked_until <= now
            or event is None or client is None or pref is None
            or client.registration_status != "active" or client.telegram_id not in allowed_ids
            or event.id <= min_event_id or event.event_type != (DEMO_EVENT_TYPE if demo else "became_available")
            or event.quantity_before > 0 or event.quantity_after <= 0
            or not now - timedelta(hours=EVENT_TTL_HOURS) <= event.detected_at <= now
            or not may_contact(pref, event.detected_at, now)
        ):
            await mark_delivery(session, notification_id, token, "skipped",
                                error="Согласие, частота, клиент или событие больше не актуальны")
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
        warehouse = "Образцовый 2 ФЕНИКС" if event.warehouse_code == "sample" else WAREHOUSE_NAMES[event.warehouse_code]
        message = (
            f"⭐ Снова в наличии для вашего бизнеса\n\n{match.product.name}\n"
            f"📍 {warehouse}\n"
            f"Свободный остаток: {quantity_text(match.product.stocks[event.warehouse_code])} "
            f"{match.product.unit or 'ед. учёта'}\n\n{match.reason}"
        )
        if demo:
            message = "🧪 ТЕСТ ЕЦЗ · имитация события наличия\n\n" + message
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📦 Открыть товар", callback_data=f"ux:bitem:{event.moysklad_id}:1")],
            [InlineKeyboardButton(text="⚙️ Настроить уведомления", callback_data="ux:alert:open")],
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
    bot, session_factory, allowed_telegram_ids: frozenset[int], *, min_event_id: int = 0
) -> str | None:
    """Коммит заявки до обращения к Telegram; статус — отдельной транзакцией."""
    async with session_factory() as session:
        async with session.begin():
            claimed = await claim_delivery(session, allowed_telegram_ids)
    if claimed is None:
        return None
    notification_id, token = claimed
    async with session_factory() as session:
        source = await session.scalar(select(StockNotification.source).where(
            StockNotification.id == notification_id, StockNotification.lock_token == token,
        ))
        if source != "personal":
            payload = await delivery_payload(session, notification_id, token, min_event_id=min_event_id)
    if source == "personal":
        return await deliver_personal(bot, session_factory, notification_id, token, allowed_telegram_ids, min_event_id)
    if payload is None:
        result, error, wait = "skipped", "Клиент/подписка/остаток/событие больше не актуальны", None
    elif payload.telegram_id not in allowed_telegram_ids:
        # Защита даже от ошибочной конфигурации выборки SQL.
        result, error, wait = "skipped", "Telegram ID отсутствует в тестовом allowlist", None
    else:
        try:
            await bot.send_message(chat_id=payload.telegram_id, text=format_stock_message(payload))
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            result, error, wait = "skipped", type(exc).__name__, None
        except TelegramRetryAfter as exc:
            result, error, wait = "failed", "TelegramRetryAfter", int(exc.retry_after)
        except Exception as exc:
            logger.exception("Telegram: не удалось доставить stock_notification=%s", notification_id)
            result, error, wait = "failed", type(exc).__name__, None
        else:
            result, error, wait = "sent", None, None
    async with session_factory() as session:
        async with session.begin():
            ok = await mark_delivery(session, notification_id, token, result, error=error, retry_after=wait)
    if not ok:
        logger.error("Lease изменился во время доставки уведомления №%s; возможен повтор", notification_id)
    return result
