"""Read-only export of local test catalog and manual classification, not clients."""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
from uuid import UUID

from app.db.safety import TEST_DB_NAME

ROOT = Path(__file__).resolve().parent
REVISION = "20261204_03"
FORMAT = 1
# Exact column allowlist (not SELECT *); fixed table and primary-key order.
TABLES = {
    "classification_business_types": (
        ("code", "name", "assignable"), ("code",)),
    "classification_products": (
        ("item_id", "assortment_type", "name", "article", "group_id", "group_path",
         "archived", "is_working", "in_catalog", "last_seen_at"), ("item_id",)),
    "product_classification_states": (
        ("item_id", "status", "version", "updated_by", "note", "updated_at"), ("item_id",)),
    "product_business_assignments": (
        ("item_id", "business_code"), ("item_id", "business_code")),
    "product_classification_history": (
        ("id", "item_id", "version", "actor_telegram_id", "before_data",
         "after_data", "created_at"), ("id",)),
}
STATUSES = ("new", "classified", "none", "deferred")
MAX_BYTES = 128 * 1024 * 1024


class ExportError(ValueError):
    """Validated, safe-to-display export error (never contains row data)."""


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ExportError("Повторяющийся ключ в JSON")
        result[key] = value
    return result


def require(condition, reason):
    if not condition:
        raise ExportError(reason)


def integer(value, *, minimum=0, maximum=2**63-1):
    return type(value) is int and minimum <= value <= maximum


def string(value, maximum, *, nullable=False, nonempty=False):
    return ((value is None and nullable) or
            (isinstance(value, str) and len(value) <= maximum and
             (not nonempty or bool(value)) and "\x00" not in value))


def uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def timestamp(value):
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError, OverflowError):
        return False


def normalize_codes(codes):
    # Existing read model aliases historical confectionery assignments.
    return {"confectionery_production" if c == "confectionery" else c for c in codes}


def snapshot(data, version, all_codes, *, after=False):
    keys = {"status", "version", "business_codes", "note"}
    require(isinstance(data, dict) and (set(data) == keys or
            (after and set(data) == keys | {"action"} and data["action"] == "global_reset"
             and data["status"] == "new")), "Некорректный состав истории классификации")
    codes = data["business_codes"]
    require(data["status"] in STATUSES and integer(data["version"], maximum=2**31-1)
            and data["version"] == version and string(data["note"], 500, nullable=True)
            and isinstance(codes, list) and all(isinstance(code, str) and code in all_codes for code in codes)
            and len(codes) == len(set(codes)) and (data["status"] == "classified") == bool(codes),
            "Некорректная запись истории классификации")


def validate_payload(payload: dict) -> dict[str, int]:
    require(isinstance(payload, dict) and set(payload) == {
        "format", "source_database", "alembic_revision", "created_at_utc", "tables"},
        "Неизвестный формат экспорта")
    require(type(payload["format"]) is int and payload["format"] == FORMAT
            and payload["source_database"] == TEST_DB_NAME
            and payload["alembic_revision"] == REVISION
            and timestamp(payload["created_at_utc"]), "Неверная БД, ревизия или формат")
    tables = payload["tables"]
    require(isinstance(tables, dict) and set(tables) == set(TABLES),
            "В экспорте должны быть только пять разрешённых таблиц")
    for name, (columns, pk) in TABLES.items():
        rows = tables[name]
        require(isinstance(rows, list), f"Неверный формат строк {name}")
        keys = set()
        for row in rows:
            require(isinstance(row, dict) and set(row) == set(columns), f"Неверный состав столбцов {name}")
            key = tuple(row[col] for col in pk)
            require(all(isinstance(value, (str, int)) and type(value) is not bool for value in key),
                    f"Неверный ключ {name}")
            require(key not in keys, f"Дубликат ключа {name}")
            keys.add(key)
    businesses, products, states, assignments, history = (tables[name] for name in TABLES)
    require(bool(businesses) and bool(products), "Пустой каталог или справочник видов бизнеса")
    for row in businesses:
        require(string(row["code"], 32, nonempty=True) and string(row["name"], 100, nonempty=True)
                and type(row["assignable"]) is bool, "Некорректный вид бизнеса")
    all_codes = {row["code"] for row in businesses}
    for row in products:
        require(uuid(row["item_id"]) and row["assortment_type"] in ("product", "variant", "bundle")
                and string(row["name"], 512, nonempty=True) and string(row["article"], 150, nullable=True)
                and (row["group_id"] is None or uuid(row["group_id"]))
                and string(row["group_path"], 2048) and timestamp(row["last_seen_at"])
                and all(type(row[k]) is bool for k in ("archived", "is_working", "in_catalog")),
                "Некорректная запись каталога")
    product_ids = {row["item_id"] for row in products}
    state_by_id = {row["item_id"]: row for row in states}
    require(set(state_by_id) == product_ids, "Каталог и состояния не совпадают")
    by_item = defaultdict(set)
    for row in assignments:
        require(string(row["business_code"], 32) and row["item_id"] in state_by_id
                and row["business_code"] in all_codes,
                "Назначение с неизвестным товаром или видом бизнеса")
        by_item[row["item_id"]].add(row["business_code"])
    for row in states:
        v = row["version"]
        require(row["status"] in STATUSES and integer(v, maximum=2**31-1)
                and ((v == 0 and row["status"] == "new" and row["updated_by"] is None)
                     or (v > 0 and integer(row["updated_by"], minimum=1)))
                and string(row["note"], 500, nullable=True) and timestamp(row["updated_at"])
                and (row["status"] == "classified") == bool(by_item[row["item_id"]]),
                "Некорректное состояние классификации")
    history_by_item = defaultdict(dict)
    for row in history:
        item, version = row["item_id"], row["version"]
        require(string(item, 36) and item in state_by_id and integer(row["id"], minimum=1)
                and integer(version, minimum=1, maximum=2**31-1)
                and integer(row["actor_telegram_id"], minimum=1) and timestamp(row["created_at"]),
                "Некорректный ключ истории классификации")
        require(version not in history_by_item[item], "Повторяющаяся версия истории")
        snapshot(row["before_data"], version-1, all_codes)
        snapshot(row["after_data"], version, all_codes, after=True)
        history_by_item[item][version] = row
    for item, state in state_by_id.items():
        versions = history_by_item[item]
        maximum = state["version"]
        require(len(versions) == maximum and (not versions or (min(versions) == 1 and max(versions) == maximum)),
                "История разметки неполна")
        if maximum:
            last = versions[maximum]
            data = last["after_data"]
            require(data["status"] == state["status"] and data["note"] == state["note"]
                    and normalize_codes(data["business_codes"]) == normalize_codes(by_item[item])
                    and last["actor_telegram_id"] == state["updated_by"],
                    "Последняя запись истории не совпадает с текущей разметкой")
    return {name: len(tables[name]) for name in TABLES}


def payload_bytes(payload) -> bytes:
    validate_payload(payload)
    return canonical({"payload": payload, "payload_sha256": hashlib.sha256(canonical(payload)).hexdigest()}) + b"\n"


def verify_bytes(raw: bytes) -> dict[str, int]:
    require(0 < len(raw) <= MAX_BYTES, "Недопустимый размер файла")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    require(isinstance(data, dict) and set(data) == {"payload", "payload_sha256"}
            and isinstance(data["payload_sha256"], str), "Неверная структура файла")
    require(hmac.compare_digest(data["payload_sha256"], hashlib.sha256(canonical(data["payload"])).hexdigest()),
            "Контрольная сумма содержимого не совпадает")
    return validate_payload(data["payload"])


async def read_catalog() -> dict:
    from run_schema_audit import select_test_database
    select_test_database()
    from sqlalchemy import text
    from app.db.database import engine
    from app.db.safety import assert_test_database
    from app.db.schema_audit import inspect_schema
    assert_test_database(engine)
    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
                if await conn.scalar(text("SELECT current_database()")) != TEST_DB_NAME:
                    raise ExportError("Экспорт разрешён только из локальной тестовой БД")
                report = await conn.run_sync(inspect_schema)
                if (not report["ok"] or report["read_only"] != "on"
                        or report["alembic_current"] != [REVISION] or report["alembic_head"] != [REVISION]):
                    raise ExportError("Схема, режим чтения или ревизия БД не соответствуют формату экспорта")
                tables = {}
                for name, (columns, pk) in TABLES.items():
                    select_columns = ", ".join(f'"{c}"' for c in columns)
                    order = ", ".join(f'"{c}"' for c in pk)
                    sql = f'SELECT row_to_json(r)::text FROM (SELECT {select_columns} FROM public."{name}" ORDER BY {order}) r'
                    tables[name] = [json.loads(row) for row in (await conn.execute(text(sql))).scalars()]
                payload = dict(format=FORMAT, source_database=TEST_DB_NAME, alembic_revision=REVISION,
                               created_at_utc=datetime.now(timezone.utc).isoformat(), tables=tables)
                validate_payload(payload)
                return payload
    finally:
        await engine.dispose()


def write_export(path: Path, payload: dict) -> str:
    raw = payload_bytes(payload)
    verify_bytes(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return hashlib.sha256(raw).hexdigest()


def read_file(path: Path) -> bytes:
    with path.open("rb") as file:
        return file.read(MAX_BYTES+1)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--export", action="store_true", help="Создать новый файл в backups/catalog")
    action.add_argument("--verify", type=Path, help="Офлайн-проверка готового JSON, без БД")
    args = parser.parse_args(argv)
    try:
        if args.verify:
            raw = read_file(args.verify)
            counts = verify_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            print(f"[CATALOG EXPORT] Проверен {args.verify.name}; SHA256={digest}")
        else:
            payload = asyncio.run(read_catalog())
            counts = validate_payload(payload)
            name = datetime.now(timezone.utc).strftime("catalog_%Y%m%d_%H%M%S_%f.json")
            path = ROOT / "backups" / "catalog" / name
            digest = write_export(path, payload)
            print(f"[CATALOG EXPORT] Создан backups/catalog/{name}; SHA256={digest}")
        for name, count in counts.items():
            print(f"[CATALOG EXPORT] {name}: {count}")
        print("[CATALOG EXPORT] OK: только каталог и классификация")
        return 0
    except ExportError as exc:
        print(f"[CATALOG EXPORT] Ошибка: {exc}")
    except Exception as exc:
        print(f"[CATALOG EXPORT] Ошибка: {type(exc).__name__}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
