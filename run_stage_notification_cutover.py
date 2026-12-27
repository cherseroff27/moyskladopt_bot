"""Freeze a notification baseline ONLY in the isolated local staging database.

No Telegram bot is created. This does not enable notification delivery.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path

from run_stage_stock_sync import ROOT, select_stage


def cutoff_path(stage_db: str) -> Path:
    return ROOT / "backups" / "stages" / (stage_db + ".cutover.json")


async def baseline(stage_db: str, receipt: dict, *, apply: bool) -> dict:
    from sqlalchemy import func, select, text, update
    from app.db.database import engine
    from app.db.safety import ALLOWED_HOSTS, TEST_DB_PORT
    from app.models.personal_stock_preference import PersonalStockPreference
    from app.models.product_classification import ProductBusinessAssignment, ProductClassificationHistory
    from app.models.stock_notification import StockNotification
    from app.models.stock_warehouse import WarehouseStockEvent, WarehouseStockSyncState
    try:
        url = engine.url
        if url.database != stage_db or url.host not in ALLOWED_HOSTS or url.port != TEST_DB_PORT:
            raise RuntimeError("Запрещено подключение: требовалась локальная проверочная БД")
        path = cutoff_path(stage_db)
        if apply and path.exists():
            raise FileExistsError("Точка отсчёта уже сохранена; повторное назначение запрещено")
        async with engine.begin() as conn:
            if not apply:
                await conn.execute(text("SET TRANSACTION READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            if await conn.scalar(text("SELECT current_database()")) != stage_db:
                raise RuntimeError("PostgreSQL подтвердил другую базу")
            assignments = await conn.scalar(select(func.count()).select_from(ProductBusinessAssignment))
            history = await conn.scalar(select(func.count()).select_from(ProductClassificationHistory))
            if (assignments != receipt["after"]["product_business_assignments"]
                    or history != receipt["after"]["product_classification_history"]):
                raise RuntimeError("Классификация проверочной базы изменилась")
            ready = await conn.scalar(select(func.count()).select_from(WarehouseStockSyncState)
                                      .where(WarehouseStockSyncState.completed_runs > 0))
            if ready != 2:
                raise RuntimeError("До фиксации порога нужны снимки обоих складов")
            pending = await conn.scalar(select(func.count()).select_from(StockNotification)
                                        .where(StockNotification.status.in_(("pending", "sending", "failed"))))
            if pending:
                raise RuntimeError("В проверочной базе есть недоставленные задания; запуск запрещён")
            cursor = await conn.scalar(select(func.coalesce(func.max(WarehouseStockEvent.id), 0)))
            contacts = await conn.scalar(select(func.count()).select_from(PersonalStockPreference)
                                         .where(PersonalStockPreference.last_contact_at.is_not(None)))
            if apply:
                await conn.execute(update(PersonalStockPreference).values(last_contact_at=None)
                                   .where(PersonalStockPreference.last_contact_at.is_not(None)))
        result = {"format": 1, "database": stage_db, "max_stock_event_id": cursor,
                  "personal_contact_dates_cleared": contacts if apply else 0,
                  "created_at_utc": datetime.now(timezone.utc).isoformat(),
                  "status": "staging_only_no_telegram"}
        if apply:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(result, file, ensure_ascii=False, indent=2)
                file.write("\n")
        print(f"[STAGE CUTOVER] БД {stage_db}; событий до старта: ID <= {cursor}; "
              f"недоставленных заданий: {pending}")
        print(f"[STAGE CUTOVER] Дат последнего контакта: {contacts}; "
              + ("сброшены только в проверочной БД" if apply else "режим чтения"))
        if apply:
            print(f"[STAGE CUTOVER] Контрольная запись: {path.relative_to(ROOT)}; отправка Telegram не включена")
        return result
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-db", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Только чтение; ничего не фиксировать")
    mode.add_argument("--apply", action="store_true", help="Зафиксировать порог в проверочной базе без отправки")
    args = parser.parse_args(argv)
    receipt = select_stage(args.stage_db)
    asyncio.run(baseline(args.stage_db, receipt, apply=args.apply))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
