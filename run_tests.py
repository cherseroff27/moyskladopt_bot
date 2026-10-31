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

PROJECT_ROOT = Path(__file__).resolve().parent


def main() -> int:
    parser = argparse.ArgumentParser(description="Безопасный запуск тестов бота")
    parser.add_argument("-v", "--verbose", action="store_true", help="Подробный вывод")
    args = parser.parse_args()

    # Важно: выполняем ДО первого импорта app.core.config / app.db.database.
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        print("ОШИБКА: конфигурация БД уже загружена до выбора тестового окружения.", file=sys.stderr)
        return 2

    # Переменная окружения для процесса Python имеет приоритет над .env.
    from tests.db_safety import TEST_DB_NAME, assert_test_database
    os.environ["DB_NAME"] = TEST_DB_NAME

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
                # Таблицы созданы Alembic, а не копированием рабочих данных.
                missing = []
                for table_name in ("clients", "registration_decisions", "alembic_version"):
                    name = await connection.scalar(
                        text("SELECT to_regclass(:table_name)"),
                        {"table_name": f"public.{table_name}"},
                    )
                    if name is None:
                        missing.append(table_name)
                if missing:
                    raise RuntimeError(
                        "В тестовой базе отсутствуют таблицы: " + ", ".join(missing)
                        + ". Примените Alembic к тестовой БД."
                    )
        finally:
            await engine.dispose()

    try:
        asyncio.run(check_real_connection())
    except Exception as exc:
        print(f"ОШИБКА проверки тестовой PostgreSQL: {exc}", file=sys.stderr)
        return 2

    print(f"[TEST] Подключение проверено: {TEST_DB_NAME}", flush=True)
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(PROJECT_ROOT / "tests"),
        pattern="test_*.py",
        top_level_dir=str(PROJECT_ROOT),
    )
    result = unittest.TextTestRunner(verbosity=2 if args.verbose else 1).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
