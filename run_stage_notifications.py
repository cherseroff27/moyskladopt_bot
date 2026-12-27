"""Prepare stock notification outbox in an isolated staging DB; never send Telegram."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json

from run_stage_notification_cutover import cutoff_path
from run_stage_stock_sync import select_stage


def load_cutover(stage_db: str) -> int:
    record = json.loads(cutoff_path(stage_db).read_text(encoding="utf-8"))
    cursor = record.get("max_stock_event_id")
    if (record.get("format") != 1 or record.get("database") != stage_db
            or record.get("status") != "staging_only_no_telegram"
            or type(cursor) is not int or not 0 <= cursor <= 9223372036854775807):
        raise ValueError("Неверная контрольная запись порога проверочной БД")
    return cursor


async def prepare(stage_db: str, receipt: dict, cursor: int, *, apply: bool) -> dict:
    from sqlalchemy import func, select, text
    from app.core.config import settings
    from app.db.database import async_session_factory, engine
    from app.db.safety import ALLOWED_HOSTS, TEST_DB_PORT
    from app.models.client import Client
    from app.models.product_classification import ProductBusinessAssignment, ProductClassificationHistory
    from app.models.stock_warehouse import WarehouseStockEvent
    from app.services.low_stock_notification_service import enqueue_low_stock
    from app.services.low_stock_policy import LowStockPolicy
    from app.services.personal_stock_service import enqueue_personal
    from app.services.stock_notification_service import EVENT_TTL_HOURS, count_queue, enqueue_new_availability

    try:
        url = engine.url
        if (url.database != stage_db or url.host not in ALLOWED_HOSTS or url.port != TEST_DB_PORT
                or settings.DB_NAME != stage_db):
            raise RuntimeError("Запрещено подключение: ожидалась только локальная проверочная БД")
        async with async_session_factory() as session:
            async with session.begin():
                if not apply:
                    await session.execute(text("SET TRANSACTION READ ONLY"))
                await session.execute(text("SET LOCAL statement_timeout = '30s'"))
                if await session.scalar(text("SELECT current_database()")) != stage_db:
                    raise RuntimeError("PostgreSQL подтвердил другую базу")
                expected = receipt["after"]
                assignments = await session.scalar(select(func.count()).select_from(ProductBusinessAssignment))
                history = await session.scalar(select(func.count()).select_from(ProductClassificationHistory))
                if (assignments != expected["product_business_assignments"]
                        or history != expected["product_classification_history"]):
                    raise RuntimeError("Классификация проверочной базы изменилась")
                maximum = await session.scalar(select(func.coalesce(func.max(WarehouseStockEvent.id), 0)))
                if cursor > maximum:
                    raise RuntimeError("Контрольный порог больше максимального ID складских событий")
                allowed = frozenset((await session.scalars(
                    select(Client.telegram_id).where(Client.registration_status == "active")
                )).all())
                created = personal = low_stock = 0
                if apply:
                    now = datetime.now(timezone.utc)
                    parameters = dict(min_event_id=cursor, now=now,
                                      cutoff=now - timedelta(hours=EVENT_TTL_HOURS))
                    policy = LowStockPolicy(
                        settings.low_stock_drop_percent, settings.low_stock_limit,
                        {unit.strip().casefold(): cap for unit, cap in settings.low_stock_limits_by_unit.items()},
                        settings.low_stock_cooldown_hours,
                    )
                    # Documents are not synced by the staging warehouse snapshot.
                    # Only warehouse events newer than the frozen cutover participate.
                    created = await enqueue_new_availability(
                        session, now=now, min_event_id=cursor,
                        arrivals_enabled=False, allowed_ids=allowed,
                    )
                    personal = await enqueue_personal(session, allowed, arrivals_enabled=False, **parameters)
                    low_stock = await enqueue_low_stock(session, policy, allowed, **parameters)
                queue = await count_queue(session)
        result = {"cutover": cursor, "current_event_id": maximum, "active_clients": len(allowed),
                  "new": created + personal + low_stock, "queue": queue}
        print(f"[STAGE NOTIFY] {stage_db}; события ID > {cursor}; сейчас максимум {maximum}; "
              f"активных клиентов: {len(allowed)}", flush=True)
        if apply:
            print(f"[STAGE NOTIFY] Новых заданий: подписки {created}, персональные {personal}, "
                  f"снижение остатка {low_stock}; очередь: {queue}", flush=True)
        else:
            print(f"[STAGE NOTIFY] Режим чтения; очередь: {queue}", flush=True)
        print("[STAGE NOTIFY] Только проверочная БД; отправка Telegram отключена", flush=True)
        return result
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-db", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Только чтение")
    mode.add_argument("--prepare", action="store_true", help="Создать задания без отправки Telegram")
    args = parser.parse_args(argv)
    receipt = select_stage(args.stage_db)
    cursor = load_cutover(args.stage_db)
    asyncio.run(prepare(args.stage_db, receipt, cursor, apply=args.prepare))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
