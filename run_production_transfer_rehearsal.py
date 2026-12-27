"""Create and verify a local test DB snapshot for a future production transfer.

Restores ONLY to a randomly named disposable database in the local Docker instance.
Never connects to production, modifies the source, or sends notifications.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from dotenv import dotenv_values

from run_production_prepare import TABLES
from run_verify_test_backup import docker

ROOT = Path(__file__).resolve().parent
ISOLATED_DB_RE = re.compile(r"^ecz_(?:transfer_check|stage)_[0-9a-f]{16}$")


def backup_snapshot(path: Path) -> str:
    # This selector must precede all imports that initialize app settings/engine.
    from run_schema_audit import audit, select_test_database
    select_test_database()
    from run_schema_migrations import create_backup
    report = asyncio.run(audit())
    if not report["ok"]:
        raise RuntimeError("Схема тестовой базы отличается от моделей; копия не создана")
    return create_backup(path)


def cutover_sql(name: str) -> str:
    """Run only inside a database generated for the rehearsal or staging."""
    if not ISOLATED_DB_RE.fullmatch(name):
        raise ValueError("Cutover разрешён только в изолированной тестовой копии")
    guard = ("DO $$BEGIN IF current_database() <> '" + name +
             "' OR NOT EXISTS (SELECT 1 FROM stock_arrival_notification_start WHERE id = 1) "
             "THEN RAISE EXCEPTION 'wrong or incomplete cutover rehearsal database'; END IF; END$$")
    return "; ".join((
        "BEGIN", "SET LOCAL statement_timeout = '30s'", guard,
        "UPDATE stock_notifications SET status = 'skipped', locked_until = NULL, "
        "lock_token = NULL, last_error = 'Пропущено при переносе тестовой истории' "
        "WHERE status IN ('pending', 'failed', 'sending')",
        "UPDATE personal_stock_preferences SET last_contact_at = NULL WHERE last_contact_at IS NOT NULL",
        "UPDATE stock_arrival_notification_start SET started_at = now() WHERE id = 1",
        "COMMIT",
    ))


def read_restored_inventory(name: str, user: str) -> dict:
    if not ISOLATED_DB_RE.fullmatch(name):
        raise ValueError("Инвентаризация разрешена только в изолированной копии")
    from alembic.script import ScriptDirectory
    from app.db.schema_audit import alembic_config
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    fields = ["'alembic_revision', (SELECT version_num FROM alembic_version)",
              "'database', current_database()",
              "'max_stock_event_id', (SELECT coalesce(max(id), 0) FROM stock_warehouse_events)",
              "'notification_statuses', (SELECT coalesce(json_object_agg(status, n), '{}'::json) "
              "FROM (SELECT status, count(*) AS n FROM stock_notifications GROUP BY status) s)"]
    for table in TABLES:
        fields.append(f"'{table}', (SELECT count(*) FROM \"{table}\")")
    query = "SELECT json_build_object(" + ", ".join(fields) + ")"
    output = docker(["psql", "-U", user, "-d", name, "-X", "-At",
                     "-v", "ON_ERROR_STOP=1", "-c", query], timeout=120)
    report = json.loads(output)
    if report["database"] != name or report["alembic_revision"] != head:
        raise RuntimeError("Восстановленная копия не соответствует ожидаемой базе и ревизии Alembic")
    if any(not isinstance(report[table], int) or report[table] < 0 for table in TABLES):
        raise RuntimeError("Неверные количества записей в восстановленной копии")
    if not isinstance(report["max_stock_event_id"], int) or report["max_stock_event_id"] < 0:
        raise RuntimeError("Неверная точка отсчёта складских событий")
    del report["database"]
    return report


def restored_inventory(path: Path, *, prepare_cutover: bool = False) -> dict:
    """Restore into a new disposable DB, inspect counts, always delete that DB."""
    user = dotenv_values(ROOT / ".env").get("DB_USER")
    if not user:
        raise RuntimeError("В .env отсутствует DB_USER")
    name = "ecz_transfer_check_" + uuid4().hex[:16]
    created = False
    try:
        docker(["createdb", "-U", user, name])
        created = True
        with path.open("rb") as stream:
            docker(["pg_restore", "-U", user, "--no-owner", "--no-acl", "-d", name],
                   stdin=stream, timeout=600)
        if prepare_cutover:
            docker(["psql", "-U", user, "-d", name, "-X", "-q",
                    "-v", "ON_ERROR_STOP=1", "-c", cutover_sql(name)], timeout=120)
        return read_restored_inventory(name, user)
    finally:
        if created:
            docker(["dropdb", "-U", user, "--force", name])


def rehearse(path: Path) -> dict:
    path = path.resolve()
    if path.exists():
        raise FileExistsError("Архив уже существует; укажите новое имя")
    if path.suffix.lower() != ".dump":
        raise ValueError("Имя архива должно заканчиваться на .dump")
    manifest_path = path.with_suffix(".manifest.json")
    if manifest_path.exists():
        raise FileExistsError("Отчёт с таким именем уже существует; выберите новое имя")
    digest = backup_snapshot(path)
    print(f"[TRANSFER] Архив создан: {path.name}; SHA-256 {digest}", flush=True)
    report = restored_inventory(path)
    manifest = {
        "format": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "archive_name": path.name,
        "sha256": digest,
        "source_database": "moyskladopt_bot_test_db",
        "restored": report,
        "warning": "This snapshot contains test notification history; production sending must stay disabled until cutover.",
    }
    descriptor = os.open(manifest_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        json.dump(manifest, output, ensure_ascii=False, indent=2)
        output.write("\n")
    print(f"[TRANSFER] Проверено восстановлением; Alembic {report['alembic_revision']}", flush=True)
    for key in ("clients", "stock_subscriptions", "supply_requests",
                "product_business_assignments", "product_classification_history"):
        print(f"[TRANSFER] {key}: {report[key]}", flush=True)
    print(f"[TRANSFER] Очередь: {report['notification_statuses']}; максимум ID складских событий: {report['max_stock_event_id']}", flush=True)
    print(f"[TRANSFER] Отчёт: {manifest_path.name}; временная база удалена; рабочая база не затронута", flush=True)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=Path, help="Новый путь к локальному .dump (персональные данные)")
    args = parser.parse_args(argv)
    path = args.backup or (ROOT / "backups" /
                           ("transfer_preview_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f") + ".dump"))
    rehearse(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
