"""Сквозная проверка C1.4 на одном разрешённом аккаунте тестового бота."""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone

from run_stock_notifications import (
    bot_preflight, configure_safety, notification_watermark, verify_database, verify_watermark_not_ahead,
)


async def run(telegram_id: int, send: bool, allowed: frozenset[int]) -> None:
    from sqlalchemy import select, text

    from app.core.config import settings
    from app.db.database import async_session_factory, engine
    from app.models.client import Client
    from app.models.personal_stock_preference import PersonalStockPreference
    from app.models.stock_notification import StockNotification
    from app.models.stock_subscription import StockSubscription
    from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockEvent
    from app.services.personal_stock_service import DEMO_EVENT_TYPE, PROFILE_LIMIT, enqueue_personal, fresh_stock, may_contact
    from app.services.purchase_profile_service import load_purchase_profile
    from app.services.stock_notification_service import EVENT_TTL_HOURS, claim_delivery, deliver_personal

    engine.echo = False
    bot = None
    try:
        if telegram_id not in allowed:
            raise RuntimeError("Telegram ID отсутствует в TEST_TELEGRAM_IDS")
        watermark = notification_watermark()
        await verify_database()
        await verify_watermark_not_ahead(watermark)
        if send:
            bot = await bot_preflight(settings.bot_token)
        async with async_session_factory.begin() as session:
            if not send:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            now = datetime.now(timezone.utc)
            client_id = await session.scalar(select(Client.id).where(
                Client.telegram_id == telegram_id, Client.registration_status == "active",
            ))
            if client_id is None:
                raise RuntimeError("У выбранного Telegram ID нет активного клиента")
            preference = await session.get(PersonalStockPreference, client_id)
            if preference is None or preference.enabled_since is None:
                raise RuntimeError("Включите персональные уведомления в разделе «Для вашего бизнеса»")
            if not may_contact(preference, now, now):
                raise RuntimeError("Ещё действует интервал между персональными уведомлениями")
            pending = await session.scalar(select(StockNotification.id).where(
                StockNotification.client_id == client_id, StockNotification.source == "personal",
                StockNotification.status.in_(("pending", "sending")),
            ).limit(1))
            if pending is not None:
                raise RuntimeError(f"У клиента уже есть персональное задание #{pending} в очереди")
            profile = await load_purchase_profile(session, client_id, limit=PROFILE_LIMIT)
            subscriptions = set((await session.execute(select(
                StockSubscription.moysklad_id, StockSubscription.warehouse_code,
            ).where(StockSubscription.client_id == client_id))).all())
            candidate = next((
                (entry, code) for entry in profile.recommendations for code in WAREHOUSE_CODES
                if (entry.product.item_id, code) not in subscriptions
                and fresh_stock(entry.product, code, profile.warehouse_snapshots, now)
            ), None)
            if candidate is None:
                raise RuntimeError(
                    "В подборке нет товара со свежим положительным остатком и без ручной подписки на этот склад. "
                    "Если остатки устарели, обновите их: python run_warehouse_stock_sync.py --apply"
                )
            entry, code = candidate
            print(f"[DEMO] Клиент #{client_id} · {entry.product.name} · склад {code}")
            print(f"[DEMO] {entry.reason}")
            if not send:
                print("[DEMO] Предпросмотр завершён. Для одного тестового сообщения добавьте --send.")
                return
            event = WarehouseStockEvent(
                moysklad_id=entry.product.item_id, warehouse_code=code, event_type=DEMO_EVENT_TYPE,
                quantity_before=0, quantity_after=entry.product.stocks[code], detected_at=now,
            )
            session.add(event)
            await session.flush()
            event_id = event.id
            target = frozenset({telegram_id})
            if await enqueue_personal(session, target, min_event_id=watermark, now=now,
                                      cutoff=now - timedelta(hours=EVENT_TTL_HOURS), demo_event_id=event_id) != 1:
                raise RuntimeError("Не удалось создать персональное задание. Проверьте согласие и очередь.")
            job_id = await session.scalar(select(StockNotification.id).where(
                StockNotification.event_id == event_id, StockNotification.client_id == client_id,
                StockNotification.source == "personal",
            ))
            claim = await claim_delivery(session, target, demo_notification_id=job_id) if job_id is not None else None
            if claim is None:
                raise RuntimeError("Не удалось взять тестовое задание в обработку")
        status = await deliver_personal(
            bot, async_session_factory, *claim, target, watermark, demo=True,
            app_url=settings.ecz_app_url_android, app_url_ios=settings.ecz_app_url_ios,
        )
        print(f"[DEMO] Событие #{event_id}, задание #{claim[0]} · source=personal · status={status}")
        if status != "sent":
            async with async_session_factory() as session:
                job = await session.get(StockNotification, claim[0])
                reason = job.last_error if job is not None else None
            raise RuntimeError(reason or "Тестовое сообщение пропущено")
    finally:
        if bot is not None:
            await bot.session.close()
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--telegram-id", required=True, type=int)
    parser.add_argument("--send", action="store_true", help="Создать тестовое событие и отправить одно сообщение")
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
