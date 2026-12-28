"""One-shot empty production database bootstrap and read-only catalog verification.

No Telegram/MoySklad credentials or services are used. Input is exact JSON bytes
on stdin with the separately verified file SHA-256. All bootstrap changes are
atomic, including schema migrations and history identity restart.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import sys

from app.db.production_safety import (
    DATABASE, ProductionSafetyError, assert_production_connection,
    assert_production_url, configure_bootstrap_migration,
)
from run_production_catalog_export import (
    TABLES, REVISION, MAX_BYTES, ExportError, canonical, unique_object, verify_bytes,
)

REFERENCE = "classification_business_types"
HISTORY = "product_classification_history"
TIMESTAMP_COLUMNS = {
    "classification_products": "last_seen_at",
    "product_classification_states": "updated_at",
    HISTORY: "created_at",
}
LOCK_ID = 2026122802


class BootstrapError(RuntimeError):
    """Fixed diagnostic only; no private rows or credentials."""


def parse_catalog(raw: bytes, expected_sha: str):
    if (not re.fullmatch(r"[a-fA-F0-9]{64}", expected_sha)
            or not 0 < len(raw) <= MAX_BYTES
            or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected_sha.lower())):
        raise BootstrapError("SHA-256 файла не совпадает или недопустимый размер")
    verify_bytes(raw)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)["payload"]


def normalized_rows(name, rows):
    """PostgreSQL may reformat timestamps and collations; compare their meaning."""
    _, pk = TABLES[name]
    ts = TIMESTAMP_COLUMNS.get(name)
    result = []
    for row in rows:
        item = dict(row)
        if ts:
            item[ts] = datetime.fromisoformat(item[ts]).astimezone(timezone.utc).isoformat()
        result.append(item)
    return sorted(result, key=lambda row: tuple(row[key] for key in pk))


def compare_rows(name, expected, actual):
    if canonical(normalized_rows(name, expected)) != canonical(normalized_rows(name, actual)):
        raise BootstrapError(f"Данные таблицы {name} не совпадают с экспортом")


def next_history_id(tables):
    value = max((row["id"] for row in tables[HISTORY]), default=0) + 1
    if value >= 2**63:
        raise BootstrapError("Счётчик истории исчерпан")
    return value


def sql_ident(name):
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise BootstrapError("Недопустимый идентификатор таблицы или столбца")
    return '"' + name + '"'


def read_rows(conn, name):
    from sqlalchemy import text
    columns, pk = TABLES[name]
    select = ", ".join(map(sql_ident, columns))
    order = ", ".join(map(sql_ident, pk))
    result = conn.execute(text(
        f"SELECT row_to_json(r)::text FROM (SELECT {select} FROM public.{sql_ident(name)} ORDER BY {order}) r"
    ))
    return [json.loads(row) for row in result.scalars()]


def insert_rows(conn, name, rows):
    from sqlalchemy import text
    if name not in TABLES or name == REFERENCE:
        raise BootstrapError("Импорт неизвестной или справочной таблицы запрещён")
    columns, _ = TABLES[name]
    fields = ", ".join(map(sql_ident, columns))
    table = "public." + sql_ident(name)
    # Composite type is the destination table itself; PostgreSQL converts JSON
    # timestamps and JSONB correctly. Data is passed as one bound parameter.
    statement = text(f"INSERT INTO {table} ({fields}) "
                     f"SELECT {fields} FROM json_populate_recordset(NULL::{table}, CAST(:rows AS json))")
    for offset in range(0, len(rows), 500):
        conn.execute(statement, {"rows": canonical(rows[offset:offset+500]).decode("utf-8")})


def assert_fresh_schema(conn):
    from sqlalchemy import text
    if conn.scalar(text("""
        SELECT EXISTS(
            SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','S','f')
        ) OR EXISTS(
            SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public'
        )
    """)):
        raise BootstrapError("Схема уже содержит объекты; повторный bootstrap запрещён")


def checked_schema(conn):
    from app.db.base import Base
    from app.db.schema_audit import inspect_schema
    report = inspect_schema(conn)
    expected = set(Base.metadata.tables) | {"alembic_version"}
    if (not report["ok"] or report["alembic_current"] != [REVISION]
            or report["alembic_head"] != [REVISION] or set(report["tables"]) != expected):
        raise BootstrapError("Схема production-БД не совпадает с текущей моделью")
    return expected


def assert_empty_other_tables(conn, names, *, before_import=False):
    from sqlalchemy import text
    allowed = {"alembic_version", REFERENCE} if before_import else {"alembic_version", *TABLES}
    empty = sorted(set(names) - allowed)
    for name in empty:
        if conn.scalar(text(f"SELECT EXISTS(SELECT 1 FROM public.{sql_ident(name)})")):
            raise BootstrapError(f"Таблица {name} не пуста: перенос прекращён")
    return len(empty)


def migrate_empty(conn):
    from alembic import command
    from alembic.script import ScriptDirectory
    from app.db.schema_audit import alembic_config
    config = alembic_config()
    if ScriptDirectory.from_config(config).get_heads() != [REVISION]:
        raise BootstrapError("Ревизия пакета не соответствует версии миграций")
    configure_bootstrap_migration(config, conn)
    command.upgrade(config, REVISION)


def reset_history_sequence(conn, tables):
    from sqlalchemy import text
    next_id = next_history_id(tables)
    # ALTER ... RESTART is transactional, unlike setval().
    conn.execute(text(f"ALTER TABLE public.{HISTORY} ALTER COLUMN id RESTART WITH {next_id}"))


def verify_history_sequence(conn, tables):
    from sqlalchemy import text
    sequence = conn.scalar(text("SELECT pg_get_serial_sequence('public.product_classification_history','id')"))
    if sequence != "public.product_classification_history_id_seq":
        raise BootstrapError("Неизвестный счётчик истории")
    last, called = conn.execute(text("SELECT last_value, is_called "
                                    "FROM public.product_classification_history_id_seq")).one()
    if last != next_history_id(tables) or called:
        raise BootstrapError("Счётчик истории не соответствует перенесённым ID")


def verify_database(conn, tables):
    names = checked_schema(conn)
    for name in TABLES:
        compare_rows(name, tables[name], read_rows(conn, name))
    empty = assert_empty_other_tables(conn, names)
    verify_history_sequence(conn, tables)
    return {"counts": {name: len(tables[name]) for name in TABLES},
            "empty_other_tables": empty, "next_history_id": next_history_id(tables)}


def bootstrap_database(conn, tables):
    # Caller must hold a transaction. No commits inside this function.
    from sqlalchemy import text
    if not conn.in_transaction():
        raise BootstrapError("Нужна внешняя транзакция bootstrap")
    if not conn.scalar(text(f"SELECT pg_try_advisory_xact_lock({LOCK_ID})")):
        raise BootstrapError("Другая операция bootstrap уже выполняется")
    assert_fresh_schema(conn)
    print("[PRODUCTION DB] Пустая схема; выполняются миграции", flush=True)
    migrate_empty(conn)
    names = checked_schema(conn)
    assert_empty_other_tables(conn, names, before_import=True)
    # Migration creates 14 reference rows. Never silently replace the reference.
    compare_rows(REFERENCE, tables[REFERENCE], read_rows(conn, REFERENCE))
    print("[PRODUCTION DB] Справочник проверен; импорт каталога и истории", flush=True)
    for name in TABLES:
        if name != REFERENCE:
            insert_rows(conn, name, tables[name])
    reset_history_sequence(conn, tables)
    print("[PRODUCTION DB] Проверка всех строк и пустых клиентских таблиц до commit", flush=True)
    return verify_database(conn, tables)


async def execute(mode, payload):
    if mode not in ("bootstrap", "verify"):
        raise BootstrapError("Неизвестный режим")
    # Imported only after a fully verified file. No application services.
    from sqlalchemy import text
    from app.db.database import engine
    assert_production_url(engine.url)
    try:
        async with engine.begin() as conn:
            if mode == "verify":
                await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
            await conn.execute(text("SET LOCAL statement_timeout = '120s'"))
            await conn.execute(text("SET LOCAL search_path TO public"))
            await conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
            await conn.run_sync(assert_production_connection)
            result = await conn.run_sync(
                bootstrap_database if mode == "bootstrap" else verify_database, payload["tables"])
        # Returning only after transaction exit/commit.
        return result
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("bootstrap", "verify"))
    parser.add_argument("--sha256", required=True, help="SHA-256 исходного проверенного JSON")
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES+1)
        payload = parse_catalog(raw, args.sha256)
        receipt = asyncio.run(execute(args.mode, payload))
        print(f"[PRODUCTION DB] {args.mode}: {DATABASE}; Alembic {REVISION}")
        print(f"[PRODUCTION DB] SHA256={args.sha256.lower()}")
        for name, count in receipt["counts"].items():
            print(f"[PRODUCTION DB] {name}: {count}")
        print(f"[PRODUCTION DB] Прочих пустых таблиц: {receipt['empty_other_tables']}; "
              f"следующий ID истории: {receipt['next_history_id']}")
        print("[PRODUCTION DB] clients=0; registrations=0; subscriptions=0; requests=0; notification_queue=0")
        print("[PRODUCTION DB] OK: каталог идентичен; внешние сервисы не запускались")
        return 0
    except (BootstrapError, ProductionSafetyError, ExportError) as exc:
        print(f"[PRODUCTION DB] Ошибка: {exc}")
    except Exception as exc:
        # Never output SQL parameters, rows, connection strings or credentials.
        state = getattr(getattr(exc, "orig", None), "sqlstate", None)
        suffix = f"; SQLSTATE={state}" if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else ""
        print(f"[PRODUCTION DB] Ошибка: {type(exc).__name__}{suffix}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
