"""Безопасная тестовая рассылка уведомлений ЕЦЗ.

python run_stock_notifications.py                 # статус, ничего не меняет
python run_stock_notifications.py --prepare       # создать outbox для свежих событий
python run_stock_notifications.py --test-send ID  # контрольное сообщение на разрешённый аккаунт
python run_stock_notifications.py --send           # отправить до 5 задач из outbox

ОГРАНИЧЕНИЯ: только moyskladopt_bot_test_db, только токен тестового бота,
только явно указанные TEST_TELEGRAM_IDS из .env.notifications.
"""
import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

from dotenv import dotenv_values
from app.core.app_links import manual_app_links_environment

ROOT = Path(__file__).resolve().parent
TOKEN_RE = re.compile(r"^(\d+):[A-Za-z0-9_-]{20,}$")
TEST_DB = "moyskladopt_bot_test_db"


def configure_safety() -> frozenset[int]:
    """Запускается ДО любого импорта app.core.config или app.db.database."""
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Конфигурация уже загружена. Запустите скрипт отдельным процессом")
    main_file = ROOT / ".env"
    manual_file = ROOT / ".env.manual"
    notify_file = ROOT / ".env.notifications"
    if not all(p.is_file() for p in (main_file, manual_file, notify_file)):
        raise RuntimeError("Нужны .env, .env.manual и .env.notifications")
    main = dotenv_values(main_file)
    manual = dotenv_values(manual_file)
    notify = dotenv_values(notify_file)
    main_token = (main.get("BOT_TOKEN") or "").strip()
    test_token = (manual.get("BOT_TOKEN") or "").strip()
    m1, m2 = TOKEN_RE.fullmatch(main_token), TOKEN_RE.fullmatch(test_token)
    if not m1 or not m2 or m1.group(1) == m2.group(1):
        raise RuntimeError("Требуются разные действительные токены основного и тестового ботов")
    parts = [p.strip() for p in (notify.get("TEST_TELEGRAM_IDS") or "").split(",") if p.strip()]
    if not parts or len(parts) > 5 or any(not p.isascii() or not p.isdecimal() or int(p) <= 0 for p in parts):
        raise RuntimeError("В .env.notifications укажите от 1 до 5 числовых TEST_TELEGRAM_IDS")
    ids = frozenset(int(x) for x in parts)
    if len(ids) != len(parts):
        raise RuntimeError("Повторяющиеся TEST_TELEGRAM_IDS")
    # Явно перезаписываем унаследованное окружение Powershell.
    os.environ.update({
        "DB_HOST": "localhost", "DB_PORT": "55432", "DB_NAME": TEST_DB,
        "DB_USER": main.get("DB_USER") or "",
        "DB_PASSWORD": main.get("DB_PASSWORD") or "",
        "BOT_TOKEN": test_token,
        **manual_app_links_environment(main, manual),
        "MOYSKLAD_TOKEN": "",  # никаких вызовов МойСклад
    })
    from app.core.config import settings
    if (settings.DB_HOST, settings.DB_PORT, settings.DB_NAME, settings.bot_token) != (
        "localhost", 55432, TEST_DB, test_token,
    ):
        raise RuntimeError("Нарушена изоляция тестовых настроек")
    return ids


def notification_watermark() -> int:
    """Однократный cutover: не рассылать события, выявленные до возобновления работы.

    Значение хранится в .env.notifications и НЕ увеличивается автоматически;
    иначе новые события никогда не попадут в очередь.
    """
    raw = (dotenv_values(ROOT / ".env.notifications").get("STOCK_NOTIFY_START_AFTER_ID") or "").strip()
    if not raw or not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
        raise RuntimeError(
            "В .env.notifications требуется STOCK_NOTIFY_START_AFTER_ID=<последний id> "
            "из stock_warehouse_events. Без этой настройки отправка заблокирована."
        )
    value = int(raw)
    if value > 9223372036854775807:
        raise RuntimeError("STOCK_NOTIFY_START_AFTER_ID выходит за пределы BIGINT")
    return value


async def verify_watermark_not_ahead(min_event_id: int) -> None:
    from sqlalchemy import func, select
    from app.db.database import async_session_factory
    from app.models.stock_warehouse import WarehouseStockEvent
    async with async_session_factory() as session:
        maximum = (await session.scalar(
            select(func.coalesce(func.max(WarehouseStockEvent.id), 0))
        )) or 0
    if min_event_id > maximum:
        raise RuntimeError(
            f"Точка отсчёта ({min_event_id}) больше текущего максимального ID события ({maximum})"
        )


async def verify_database() -> None:
    from sqlalchemy import text
    from app.db.database import engine
    async with engine.connect() as conn:
        name = await conn.scalar(text("SELECT current_database()"))
        if name != TEST_DB:
            raise RuntimeError(f"Запрещённая база: {name}")
        for name in ("clients", "stock_subscriptions", "stock_items", "stock_warehouse_events",
                     "stock_warehouse_items", "stock_notifications"):
            exists = await conn.scalar(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": "public." + name})
            if not exists:
                raise RuntimeError(f"Нет таблицы {name}; выполните Alembic upgrade head")
    print("[NOTIFY] PostgreSQL: moyskladopt_bot_test_db")


async def bot_preflight(token: str):
    from aiogram import Bot
    bot = Bot(token=token)
    try:
        me = await bot.get_me()
        if int(token.split(":", 1)[0]) != me.id:
            raise RuntimeError("ID тестового бота не соответствует токену")
        print(f"[NOTIFY] Telegram: @{me.username} (тестовый бот)")
        return bot
    except Exception:
        await bot.session.close()
        raise


async def main(args) -> None:
    allowed = configure_safety()
    min_event_id = notification_watermark()
    from app.core.config import settings
    from app.db.database import async_session_factory, engine
    from app.services.stock_notification_service import (
        EVENT_TTL_HOURS, count_queue, deliver_one, enqueue_new_availability,
    )
    from app.services.personal_stock_service import enqueue_personal, personal_candidates
    from app.services.stock_arrival_notification_service import notification_schema_ready, prepare_arrival_events
    from app.services.low_stock_notification_service import enqueue_low_stock
    from app.services.low_stock_policy import LowStockPolicy
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import text
    try:
        await verify_database()
        await verify_watermark_not_ahead(min_event_id)
        print(f"[NOTIFY] Точка отсчёта: события с ID > {min_event_id}")
        print(f"[NOTIFY] Разрешённые Telegram ID: {', '.join(map(str, sorted(allowed)))}")
        print("[NOTIFY] МойСклад: отключён. К событиям общего отчёта доступ не используется")
        async with async_session_factory() as session:
            ready = await session.scalar(text(
                "SELECT to_regclass('public.personal_stock_preferences') IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'stock_notifications' AND column_name = 'source')"
            ))
            arrivals_enabled = await notification_schema_ready(session)
        if not ready:
            raise RuntimeError("Сначала проверьте схему: python run_schema_audit.py. Для обновления используйте run_schema_migrations.py с --apply и --backup.")
        now = datetime.now(timezone.utc)
        parameters = dict(min_event_id=min_event_id, now=now, cutoff=now - timedelta(hours=EVENT_TTL_HOURS))
        policy = LowStockPolicy(
            settings.low_stock_drop_percent, settings.low_stock_limit,
            {unit.strip().casefold(): cap for unit, cap in settings.low_stock_limits_by_unit.items()},
            settings.low_stock_cooldown_hours,
        )
        if args.preview_personal:
            async with async_session_factory.begin() as session:
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                candidates = await personal_candidates(session, allowed, arrivals_enabled=arrivals_enabled, **parameters)
            print(f"[NOTIFY] Персональных кандидатов: {len(candidates)}")
            for row in candidates:
                print(f"[NOTIFY] Клиент #{row.client_id}, событие #{row.event_id}, "
                      f"{row.warehouse_code}: {row.product_name} · {row.reason}")
        if args.prepare:
            async with async_session_factory() as session:
                async with session.begin():
                    if arrivals_enabled:
                        document_events, merged = await prepare_arrival_events(session, **parameters)
                    created = await enqueue_new_availability(
                        session, now=now, min_event_id=min_event_id,
                        arrivals_enabled=arrivals_enabled, allowed_ids=allowed,
                    )
                    personal = await enqueue_personal(session, allowed, arrivals_enabled=arrivals_enabled, **parameters)
                    low_stock = await enqueue_low_stock(session, policy, allowed, **parameters)
            if arrivals_enabled:
                print(f"[NOTIFY] Событий по документам: {document_events}; объединено с появлением товара: {merged}")
            print(f"[NOTIFY] Новых заданий в очереди: {created}")
            print(f"[NOTIFY] Персональных заданий: {personal}")
            print(f"[NOTIFY] Предупреждений о снижении остатка: {low_stock}")
        if args.send or args.test_send is not None:
            bot = await bot_preflight(settings.bot_token)
            try:
                if args.test_send is not None:
                    if args.test_send not in allowed:
                        raise RuntimeError("Этот Telegram ID отсутствует в тестовом allowlist")
                    await bot.send_message(
                        chat_id=args.test_send,
                        text="🔔 ЕЦЗ: проверка доставки уведомлений. Это тестовое сообщение, не связанное с остатками.",
                    )
                    print("[NOTIFY] Тестовое сообщение отправлено")
                elif args.send:
                    counts = {}
                    for _ in range(args.limit):
                        result = await deliver_one(
                            bot, async_session_factory, allowed, min_event_id=min_event_id,
                            low_stock_policy=policy, app_url=settings.ecz_app_url_android,
                            app_url_ios=settings.ecz_app_url_ios, arrivals_enabled=arrivals_enabled,
                        )
                        if result is None:
                            break
                        counts[result] = counts.get(result, 0) + 1
                    print(f"[NOTIFY] Обработано: {counts}")
            finally:
                await bot.session.close()
        async with async_session_factory() as session:
            counts = await count_queue(session)
        print(f"[NOTIFY] Состояние очереди: {counts}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Тестовая адресная доставка складских уведомлений")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--prepare", action="store_true", help="Сформировать очередь без отправки")
    actions.add_argument("--preview-personal", action="store_true", help="Показать кандидатов без записи и Telegram")
    actions.add_argument("--send", action="store_true", help="Отправить задачи ТОЛЬКО разрешённым тестовым ID")
    actions.add_argument("--test-send", type=int, metavar="TELEGRAM_ID", help="Проверить Telegram-доставку")
    parser.add_argument("--limit", type=int, default=5, help="Максимум отправок за один запуск (1–5)")
    arguments = parser.parse_args()
    if not 1 <= arguments.limit <= 5:
        parser.error("--limit должен быть от 1 до 5")
    asyncio.run(main(arguments))
