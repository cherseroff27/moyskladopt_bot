"""Контролируемая миграция только локальной тестовой БД с обязательным pg_dump."""
import argparse
import asyncio
import hashlib
import os
from pathlib import Path
import subprocess

from run_schema_audit import audit, select_test_database

ROOT = Path(__file__).resolve().parent


def create_backup(path: Path, *, pg_dump: str | None = None) -> str:
    from app.core.config import settings
    from app.db.safety import TEST_DB_NAME
    path = path.resolve()
    if path.exists():
        raise FileExistsError("Файл резервной копии уже существует; выберите новое имя")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    command = (
        [pg_dump, "--host", settings.DB_HOST, "--port", str(settings.DB_PORT)]
        if pg_dump else ["docker", "compose", "exec", "-T", "-e", "PGPASSWORD", "postgres", "pg_dump"]
    )
    command += ["--username", settings.DB_USER, "--dbname", TEST_DB_NAME, "--format=custom"]
    env = dict(os.environ, PGPASSWORD=settings.DB_PASSWORD)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            result = subprocess.run(command, cwd=ROOT, env=env, stdout=stream,
                                    stderr=subprocess.PIPE, timeout=120)
        if result.returncode:
            raise RuntimeError("pg_dump завершился с ошибкой; миграция не запускалась. "
                               + result.stderr.decode("utf-8", errors="replace")[-1200:])
        with temporary.open("rb") as stream:
            if stream.read(5) != b"PGDMP":
                raise RuntimeError("pg_dump не создал архив PostgreSQL; миграция отменена")
        digest = hashlib.sha256(temporary.read_bytes()).hexdigest()
        # link() is exclusive: never overwrite a concurrently created backup.
        os.link(temporary, path)
        return digest
    finally:
        temporary.unlink(missing_ok=True)


async def upgrade():
    from alembic import command
    from sqlalchemy import text
    from app.db.database import engine
    from app.db.schema_audit import alembic_config, inspect_schema
    from app.db.safety import assert_test_database, TEST_DB_NAME
    assert_test_database(engine)
    try:
        async with engine.begin() as connection:
            if await connection.scalar(text("SELECT current_database()")) != TEST_DB_NAME:
                raise RuntimeError("Сервер подтвердил другую базу")
            await connection.execute(text("SET LOCAL lock_timeout = '10s'"))
            await connection.execute(text("SELECT pg_advisory_xact_lock(2026120301)"))

            def migrate(sync_connection):
                config = alembic_config()
                config.attributes["connection"] = sync_connection
                command.upgrade(config, "head")
                report = inspect_schema(sync_connection)
                if not report["ok"]:
                    raise RuntimeError("Схема после миграции не совпала с моделями: "
                                       + "; ".join(report["differences"]))
            await connection.run_sync(migrate)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Применить после резервного копирования")
    parser.add_argument("--backup", type=Path, help="Новый путь для резервной копии .dump")
    parser.add_argument("--pg-dump", help="Путь к pg_dump; по умолчанию используется Docker Compose postgres")
    args = parser.parse_args()
    if args.apply and args.backup is None:
        parser.error("--apply требует --backup с новым именем файла")
    select_test_database()
    before = asyncio.run(audit())
    print(f"[MIGRATE] {before['database']}; Alembic {before['alembic_current']} -> {before['alembic_head']}")
    if before["ok"]:
        print("[MIGRATE] Схема уже актуальна; изменений нет")
        return 0
    if not args.apply:
        print("[MIGRATE] Проверка без изменений. Для применения нужны --apply и --backup")
        return 1
    checksum = create_backup(args.backup, pg_dump=args.pg_dump)
    print(f"[BACKUP] {args.backup.name}; SHA-256 {checksum}")
    asyncio.run(upgrade())
    print("[MIGRATE] OK: схема и модели совпадают; изменения зафиксированы")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
