"""Сверка локальной тестовой PostgreSQL, моделей и Alembic без изменений."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


def select_test_database():
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Выберите тестовую БД до импорта настроек приложения")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME="moyskladopt_bot_test_db")


async def audit(*, count_rows=False):
    from sqlalchemy import text
    from app.db.database import engine
    from app.db.schema_audit import inspect_schema
    from app.db.safety import assert_test_database, TEST_DB_NAME
    assert_test_database(engine)
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                await connection.execute(text("SET LOCAL statement_timeout = '30s'"))
                if await connection.scalar(text("SELECT current_database()")) != TEST_DB_NAME:
                    raise RuntimeError("Сервер подтвердил другую базу")
                return await connection.run_sync(lambda c: inspect_schema(c, count_rows=count_rows))
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Сохранить JSON без данных клиентов и паролей")
    parser.add_argument("--counts", action="store_true", help="Посчитать строки (может быть медленно)")
    args = parser.parse_args()
    select_test_database()
    report = asyncio.run(audit(count_rows=args.counts))
    payload = json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    print(f"[SCHEMA] {report['database']}; PostgreSQL {report['server_version']}; read-only={report['read_only']}")
    print(f"[SCHEMA] Alembic: {report['alembic_current']} -> {report['alembic_head']}; моделей: {report['model_table_count']}")
    for difference in report["differences"]:
        print("[DIFF] " + difference)
    print("[SCHEMA] OK" if report["ok"] else "[SCHEMA] Требуется сверка/миграция")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
