"""Предпросмотр и доставка одного тестового предупреждения C2."""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING

from run_stock_notifications import (
    bot_preflight, configure_safety, notification_watermark, verify_database, verify_watermark_not_ahead,
)


async def run(telegram_id: int, send: bool, allowed: frozenset[int]) -> None:
    from sqlalchemy import select, text

    from app.core.config import settings
    from app.db.database import async_session_factory, engine
    from app.models.client import Client
    from app.models.stock import StockItem
    from app.models.stock_notification import StockNotification
    from app.models.stock_subscription import StockSubscription
    from app.models.stock_unit import StockUnit
    from app.models.stock_warehouse import WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState
    from app.services.low_stock_notification_service import enqueue_low_stock, recent_low_stock_delivery
    from app.services.low_stock_policy import LOW_STOCK_DEMO, LowStockPolicy
    from app.services.personal_stock_service import STOCK_FRESHNESS
    from app.services.stock_notification_service import EVENT_TTL_HOURS, claim_delivery, deliver_low_stock

    engine.echo = False
    bot = None
    try:
        if telegram_id not in allowed:
            raise RuntimeError("Telegram ID отсутствует в TEST_TELEGRAM_IDS")
        watermark = notification_watermark()
        await verify_database()
        await verify_watermark_not_ahead(watermark)
        policy = LowStockPolicy(
            settings.low_stock_drop_percent, settings.low_stock_limit,
            {unit.strip().casefold(): cap for unit, cap in settings.low_stock_limits_by_unit.items()},
            settings.low_stock_cooldown_hours,
        )
        if send:
            bot = await bot_preflight(settings.bot_token)
        async with async_session_factory.begin() as session:
            if not send:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            now = datetime.now(timezone.utc)
            sub, stock, state = StockSubscription, WarehouseStockItem, WarehouseStockSyncState
            rows = (await session.execute(
                select(sub, StockItem.name, stock.free_on_hand, StockUnit.unit_name)
                .join(Client, Client.id == sub.client_id)
                .join(StockItem, StockItem.moysklad_id == sub.moysklad_id)
                .join(stock, (stock.moysklad_id == sub.moysklad_id) & (stock.warehouse_code == sub.warehouse_code))
                .join(state, state.warehouse_code == stock.warehouse_code)
                .outerjoin(StockUnit, StockUnit.moysklad_id == stock.moysklad_id)
                .where(Client.telegram_id == telegram_id, Client.registration_status == "active",
                       sub.created_at <= now, stock.free_on_hand > 0, state.completed_runs > 0,
                       state.last_completed_at.between(now - STOCK_FRESHNESS, now),
                       stock.last_seen_at >= state.last_completed_at)
                .order_by(sub.id)
            )).all()
            candidate = None
            for subscription, name, quantity, unit in rows:
                if quantity > policy.threshold(unit):
                    continue
                before = (quantity * 100 / (100 - policy.drop_percent)).quantize(
                    Decimal("0.000001"), rounding=ROUND_CEILING,
                )
                if before >= Decimal("1e18"):
                    continue
                event = WarehouseStockEvent(
                    moysklad_id=subscription.moysklad_id, warehouse_code=subscription.warehouse_code,
                    event_type=LOW_STOCK_DEMO, quantity_before=before, quantity_after=quantity, detected_at=now,
                )
                if not await session.scalar(select(recent_low_stock_delivery(
                    subscription.client_id, event, now - policy.cooldown,
                ))):
                    candidate = subscription, name, quantity, unit, event
                    break
            if candidate is None:
                raise RuntimeError(
                    "Нужна подписка на товар со свежим положительным остатком в пределах порога и без недавнего теста. "
                    "Обновите снимок командой python run_warehouse_stock_sync.py --apply и проверьте подписки."
                )
            subscription, name, quantity, unit, event = candidate
            print(f"[DEMO] Клиент #{subscription.client_id} · {name} · склад {subscription.warehouse_code}")
            print(f"[DEMO] Имитация {event.quantity_before:g} → {quantity:g} {unit or 'ед. учёта'}")
            if not send:
                print("[DEMO] Для одного тестового предупреждения добавьте --send.")
                return
            session.add(event)
            await session.flush()
            event_id = event.id
            target = frozenset({telegram_id})
            if await enqueue_low_stock(session, policy, target, min_event_id=watermark, now=now,
                                       cutoff=now - timedelta(hours=EVENT_TTL_HOURS), demo_event_id=event_id) != 1:
                raise RuntimeError("Не удалось создать тестовое предупреждение. Проверьте подписку и остаток.")
            job_id = await session.scalar(select(StockNotification.id).where(
                StockNotification.event_id == event_id, StockNotification.client_id == subscription.client_id,
            ))
            claim = await claim_delivery(session, target, low_stock_demo_id=job_id) if job_id is not None else None
            if claim is None:
                raise RuntimeError("Не удалось взять тестовое задание в обработку")
        status = await deliver_low_stock(
            bot, async_session_factory, *claim, target, watermark, policy=policy,
            app_url=settings.ecz_app_url_android, app_url_ios=settings.ecz_app_url_ios, demo=True,
        )
        print(f"[DEMO] Событие #{event_id}, задание #{claim[0]} · status={status}")
        if status != "sent":
            async with async_session_factory() as session:
                job = await session.get(StockNotification, claim[0])
                reason = job.last_error if job is not None else None
            raise RuntimeError(reason or "Тестовое предупреждение пропущено")
    finally:
        if bot is not None:
            await bot.session.close()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--telegram-id", required=True, type=int)
    parser.add_argument("--send", action="store_true", help="Отправить одно тестовое предупреждение")
    args = parser.parse_args()
    if args.telegram_id <= 0:
        parser.error("Укажите положительный Telegram ID")
    try:
        allowed = configure_safety()
        asyncio.run(run(args.telegram_id, args.send, allowed))
    except RuntimeError as exc:
        print(f"[DEMO] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
