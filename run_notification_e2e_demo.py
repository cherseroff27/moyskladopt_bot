"""Создать ОДНО тестовое событие наличия по уже существующей подписке.

Только moyskladopt_bot_test_db и TEST_TELEGRAM_IDS из .env.notifications.
Не обращается к МойСклад и Telegram. Без --apply ничего не записывает.

Проверка:
    python run_notification_e2e_demo.py --telegram-id 919216205
    python run_notification_e2e_demo.py --telegram-id 919216205 --apply
    python run_stock_notifications.py --prepare
    python run_stock_notifications.py --send --limit 5

ВАЖНО: это ИМИТАЦИЯ события появления товара. Фактический остаток в
МойСклад и в stock_warehouse_items не изменяется. Не запускать на рабочей БД.
"""
from __future__ import annotations

import argparse
import asyncio
from run_stock_notifications import TEST_DB, configure_safety


CANDIDATE_SQL = """
SELECT
    s.id AS subscription_id,
    s.client_id,
    s.moysklad_id,
    s.warehouse_code,
    i.name AS product_name,
    w.free_on_hand AS quantity,
    c.telegram_id
FROM stock_subscriptions AS s
JOIN clients AS c ON c.id = s.client_id
JOIN stock_items AS i ON i.moysklad_id = s.moysklad_id
JOIN stock_warehouse_items AS w
  ON w.moysklad_id = s.moysklad_id
 AND w.warehouse_code = s.warehouse_code
JOIN stock_warehouse_sync_state AS sync
  ON sync.warehouse_code = w.warehouse_code
WHERE c.telegram_id = :telegram_id
  AND c.registration_status = 'active'
  AND s.created_at <= CURRENT_TIMESTAMP
  AND w.free_on_hand > 0
  AND sync.completed_runs > 0
  AND sync.last_completed_at BETWEEN CURRENT_TIMESTAMP - CAST(:freshness AS interval) AND CURRENT_TIMESTAMP
  AND w.last_seen_at >= sync.last_completed_at
  AND s.warehouse_code IN ('main', 'sample')
  AND NOT EXISTS (
      SELECT 1
      FROM stock_warehouse_events AS e
      WHERE e.moysklad_id = s.moysklad_id
        AND e.warehouse_code = s.warehouse_code
        AND e.event_type = 'became_available'
        AND e.detected_at >= CURRENT_TIMESTAMP - INTERVAL '1 hour'
  )
  AND NOT EXISTS (
      SELECT 1
      FROM stock_subscriptions AS other_sub
      JOIN clients AS other_client ON other_client.id = other_sub.client_id
      WHERE other_sub.moysklad_id = s.moysklad_id
        AND other_sub.warehouse_code = s.warehouse_code
        AND other_client.registration_status = 'active'
        AND other_client.telegram_id <> :telegram_id
  )
ORDER BY s.id, s.warehouse_code
LIMIT 1
"""

INSERT_EVENT_SQL = """
INSERT INTO stock_warehouse_events (
    moysklad_id, warehouse_code, event_type,
    quantity_before, quantity_after, detected_at
) VALUES (
    :moysklad_id, :warehouse_code, 'became_available',
    0, :quantity_after, CURRENT_TIMESTAMP
)
RETURNING id, detected_at
"""


async def run(telegram_id: int, apply: bool) -> None:
    from sqlalchemy import text
    from app.db.database import engine
    from app.services.stock_warehouse_sync_service import STOCK_FRESHNESS

    try:
        async with engine.begin() as conn:
            actual_db = await conn.scalar(text("SELECT current_database()"))
            if actual_db != TEST_DB:
                raise RuntimeError(f"Запрещено: выбрана БД {actual_db!r}")
            if apply:
                # Защита от двух одновременных запусков этого демонстратора.
                await conn.execute(text("SELECT pg_advisory_xact_lock(2026110204)"))
            row = (await conn.execute(
                text(CANDIDATE_SQL), {"telegram_id": telegram_id, "freshness": STOCK_FRESHNESS}
            )).mappings().first()
            if row is None:
                print("[DEMO] Подходящая подписка не найдена.")
                print("[DEMO] Нужны active-клиент из allowlist, подписка на один из двух складов")
                print("[DEMO] и положительный остаток в свежем снимке. Либо событие уже создавалось за последний час.")
                print("[DEMO] Ничего не изменено.")
                return

            print(f"[DEMO] База: {actual_db}")
            print(f"[DEMO] Получатель: {row['telegram_id']} (client_id={row['client_id']})")
            print(f"[DEMO] Товар: {row['product_name']}")
            print(f"[DEMO] Склад: {row['warehouse_code']}")
            print(f"[DEMO] Фактический сохранённый остаток: {row['quantity']} ед. учёта")
            if not apply:
                print("[DEMO] Режим ПРОСМОТРА. Никакой записи в БД и отправки Telegram.")
                print("[DEMO] Для имитации события запустите команду ещё раз с --apply.")
                return

            event = (await conn.execute(text(INSERT_EVENT_SQL), {
                "moysklad_id": row["moysklad_id"],
                "warehouse_code": row["warehouse_code"],
                "quantity_after": row["quantity"],
            })).mappings().one()
            print(f"[DEMO] ТЕСТОВОЕ событие #{event['id']} создано (будет COMMIT)")
            print("[DEMO] Это НЕ подтверждённая поставка: имитация 0 -> положительный остаток.")
            print("[DEMO] «МойСклад» и таблица текущих остатков не изменялись.")
            print("[DEMO] Теперь: python run_stock_notifications.py --prepare")
            print("[DEMO] Затем: python run_stock_notifications.py --send --limit 5")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Тестовое складское событие для сквозного теста уведомлений")
    parser.add_argument("--telegram-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true", help="Создать одно событие ТОЛЬКО в тестовой БД")
    args = parser.parse_args()
    if args.telegram_id <= 0:
        parser.error("Telegram ID должен быть положительным")
    allowlist = configure_safety()  # Конфигурация до любого импорта app.*
    if args.telegram_id not in allowlist:
        parser.error("Telegram ID отсутствует в TEST_TELEGRAM_IDS — операция запрещена")
    asyncio.run(run(args.telegram_id, args.apply))
