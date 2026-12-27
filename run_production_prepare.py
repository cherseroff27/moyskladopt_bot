"""Read-only preparation for a separate production deployment.

No production connection, schema changes, data exports or Telegram sends.
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import re

from dotenv import dotenv_values
from sqlalchemy import text

from app.db.safety import TEST_DB_NAME
from run_stock_worker import MAIN_STORE_ID, SAMPLE_STORE_ID

ROOT = Path(__file__).resolve().parent
TOKEN_RE = re.compile(r"^(\d+):[A-Za-z0-9_-]{20,}$")
DATABASE_RE = re.compile(r"^[a-z][a-z0-9_]{2,62}$")
TABLES = (
    "clients", "registration_decisions", "stock_items", "stock_subscriptions",
    "personal_stock_preferences", "supply_requests", "supply_request_history",
    "classification_business_types", "classification_products",
    "product_classification_states", "product_business_assignments",
    "product_classification_history", "stock_warehouse_events",
    "stock_notifications", "stock_arrival_events", "purchase_history_lines",
)


def check_configuration(path: Path) -> dict[str, str]:
    """Validate file contents without loading them into the application's global settings."""
    if not path.is_file():
        raise ValueError(f"Нет {path.name}. Создайте его по образцу .env.production.example")
    values = dotenv_values(path)
    required = ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD",
                "BOT_TOKEN", "MOYSKLAD_TOKEN", "ADMIN_TELEGRAM_IDS",
                "CLASSIFICATION_STAFF_IDS", "STOCK_MAIN_STORE_ID", "STOCK_SAMPLE_STORE_ID")
    absent = [key for key in required if not (values.get(key) or "").strip()]
    if absent:
        raise ValueError("В рабочей конфигурации отсутствуют: " + ", ".join(absent))
    if not DATABASE_RE.fullmatch(values["DB_NAME"]) or values["DB_NAME"] == TEST_DB_NAME:
        raise ValueError("DB_NAME должен обозначать отдельную рабочую БД")
    if not values["DB_PORT"].isascii() or not values["DB_PORT"].isdecimal() or not 1 <= int(values["DB_PORT"]) <= 65535:
        raise ValueError("Некорректный DB_PORT")
    if values["DB_HOST"].strip() in ("", "0.0.0.0"):
        raise ValueError("Некорректный DB_HOST")
    token = TOKEN_RE.fullmatch(values["BOT_TOKEN"])
    if not token:
        raise ValueError("Некорректный BOT_TOKEN")
    manual = dotenv_values(ROOT / ".env.manual") if (ROOT / ".env.manual").is_file() else {}
    test_token = TOKEN_RE.fullmatch((manual.get("BOT_TOKEN") or "").strip())
    if test_token and token.group(1) == test_token.group(1):
        raise ValueError("Рабочий BOT_TOKEN принадлежит тестовому боту")
    for key in ("ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS"):
        ids = [part.strip() for part in values[key].split(",")]
        if not ids or any(not part.isascii() or not part.isdecimal() or not 0 < int(part) < 2**63 for part in ids):
            raise ValueError(f"Некорректный {key}")
        if len(set(ids)) != len(ids):
            raise ValueError(f"Повторяющиеся ID в {key}")
    for key, expected in (("STOCK_MAIN_STORE_ID", MAIN_STORE_ID),
                          ("STOCK_SAMPLE_STORE_ID", SAMPLE_STORE_ID)):
        if values[key] != expected:
            raise ValueError(f"{key} не совпадает с согласованным складом")
    return {key: values[key] for key in required}


async def test_data_inventory() -> dict[str, int | str]:
    """Count records in an explicitly selected local test DB; never read client rows."""
    from run_schema_audit import select_test_database
    select_test_database()
    from app.db.database import engine
    from app.db.safety import assert_test_database
    assert_test_database(engine)
    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
                actual = await conn.scalar(text("SELECT current_database()"))
                if actual != TEST_DB_NAME:
                    raise RuntimeError("Сервер подтвердил другую базу; инвентаризация отменена")
                revision = await conn.scalar(text("SELECT version_num FROM alembic_version"))
                result: dict[str, int | str] = {"alembic_revision": revision}
                for table in TABLES:
                    # These identifiers are a fixed source-code tuple, never user input.
                    result[table] = await conn.scalar(text(f'SELECT count(*) FROM "{table}"'))
                return result
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check-config", action="store_true", help="Проверить отдельные рабочие настройки без подключения к сети")
    action.add_argument("--inventory", action="store_true", help="Только посчитать данные в локальной тестовой БД")
    parser.add_argument("--config", type=Path, default=ROOT / ".env.production")
    args = parser.parse_args(argv)
    if args.check_config:
        try:
            values = check_configuration(args.config)
        except ValueError as exc:
            parser.exit(1, f"[PREPARE] {exc}\n")
        print(f"[PREPARE] Рабочая конфигурация проверена: БД {values['DB_NAME']}; секреты скрыты; подключения не выполнялись")
        return 0
    report = asyncio.run(test_data_inventory())
    print(f"[PREPARE] Только чтение тестовой БД; Alembic {report['alembic_revision']}")
    for table in TABLES:
        print(f"[PREPARE] {table}: {report[table]}")
    print("[PREPARE] Данные клиентов не выводились; экспорт и перенос не выполнялись")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
