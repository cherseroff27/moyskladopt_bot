"""Безопасный запуск автоматических тестов на отдельной PostgreSQL.

Из корня проекта:
    python run_tests.py -v

Не меняет .env и не подключает бота к тестовой базе в других процессах.
"""

import argparse
import asyncio
import os
import sys
import unittest
from pathlib import Path

from tests.network_safety import network_boundary

PROJECT_ROOT = Path(__file__).resolve().parent


def iter_cases(suite):
    for case in suite:
        if isinstance(case, unittest.TestSuite):
            yield from iter_cases(case)
        else:
            yield case


def select_suite(suite, *, unit_only=False):
    return unittest.TestSuite(
        case for case in iter_cases(suite)
        if not unit_only or not getattr(case, "requires_database", False)
    )


def run_suite(suite, *, verbose=False, show_output=False):
    # unittest сохраняет stdout/stderr успешных тестов и выводит их при сбое.
    # Логирование приложения не отключаем: проверка ошибок остаётся полноценной.
    return unittest.TextTestRunner(
        verbosity=2 if verbose else 1, buffer=not show_output,
    ).run(suite)


def main() -> int:
    parser = argparse.ArgumentParser(description="Безопасный запуск тестов бота")
    parser.add_argument("-v", "--verbose", action="store_true", help="Подробный вывод")
    parser.add_argument("--unit", action="store_true", help="Только тесты без PostgreSQL и сети")
    parser.add_argument("--show-output", action="store_true", help="Показывать вывод успешных тестов для отладки")
    args = parser.parse_args()

    # Важно: выполняем ДО первого импорта app.core.config / app.db.database.
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        print("ОШИБКА: конфигурация БД уже загружена до выбора тестового окружения.", file=sys.stderr)
        return 2

    # Переменная окружения для процесса Python имеет приоритет над .env.
    from tests.db_safety import TEST_DB_NAME, assert_test_database
    os.environ["DB_NAME"] = TEST_DB_NAME

    if args.unit:
        # Unit-проверки воспроизводятся без заполненного .env. Секреты им не нужны.
        os.environ.update(
            DB_HOST="localhost", DB_PORT="55432", DB_USER="bot_unit",
            DB_PASSWORD="unit-only", BOT_TOKEN="", MOYSKLAD_TOKEN="",
            ADMIN_TELEGRAM_IDS="",
        )

        # Блокировка действует и во время discovery, до первого импорта тестов.
        with network_boundary():
            suite = unittest.defaultTestLoader.discover(
                start_dir=str(PROJECT_ROOT / "tests"), pattern="test_*.py",
                top_level_dir=str(PROJECT_ROOT),
            )
            suite = select_suite(suite, unit_only=True)
            print(f"[UNIT] {suite.countTestCases()} тестов; сеть заблокирована", flush=True)
            result = run_suite(suite, verbose=args.verbose, show_output=args.show_output)
        return 0 if result.wasSuccessful() else 1

    from app.core.config import settings
    from app.db.database import engine
    from sqlalchemy import text

    assert_test_database(engine)
    if settings.DB_NAME != TEST_DB_NAME:
        print("ОШИБКА: Pydantic Settings выбрал не тестовую базу.", file=sys.stderr)
        return 2

    async def check_real_connection():
        try:
            async with engine.connect() as connection:
                actual = await connection.scalar(text("SELECT current_database()"))
                if actual != TEST_DB_NAME:
                    raise RuntimeError(
                        f"Сервер подтвердил неверную БД: {actual!r}"
                    )
                from app.db.schema_audit import inspect_schema
                report = await connection.run_sync(inspect_schema)
                if not report["ok"]:
                    raise RuntimeError(
                        "Тестовая схема не соответствует Alembic head и моделям. "
                        "Выполните python run_schema_audit.py, затем контролируемую миграцию."
                    )
        finally:
            await engine.dispose()

    try:
        asyncio.run(check_real_connection())
    except Exception as exc:
        print(f"ОШИБКА проверки тестовой PostgreSQL: {exc}", file=sys.stderr)
        return 2

    print(f"[TEST] Подключение проверено: {TEST_DB_NAME}", flush=True)
    with network_boundary(database=True):
        suite = unittest.defaultTestLoader.discover(
            start_dir=str(PROJECT_ROOT / "tests"),
            pattern="test_*.py",
            top_level_dir=str(PROJECT_ROOT),
        )
        result = run_suite(suite, verbose=args.verbose, show_output=args.show_output)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
