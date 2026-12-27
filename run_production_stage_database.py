"""Restore a verified snapshot into a NEW local staging DB; never launch services.

This is a persistent rehearsal database, not the live production database.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from uuid import uuid4

from dotenv import dotenv_values

from run_production_cutover_preview import verify_archive
from run_production_transfer_rehearsal import cutover_sql, read_restored_inventory
from run_verify_test_backup import docker

ROOT = Path(__file__).resolve().parent


def stage(archive: Path) -> dict:
    archive = archive.resolve()
    manifest = verify_archive(archive)
    user = dotenv_values(ROOT / ".env").get("DB_USER")
    if not user:
        raise RuntimeError("В .env отсутствует DB_USER")
    name = "ecz_stage_" + uuid4().hex[:16]
    receipt = ROOT / "backups" / "stages" / (name + ".json")
    created = False
    try:
        # createdb without --if-not-exists: never replace an existing database.
        docker(["createdb", "-U", user, name])
        created = True
        with archive.open("rb") as stream:
            docker(["pg_restore", "-U", user, "--no-owner", "--no-acl", "-d", name],
                   stdin=stream, timeout=600)
        before = read_restored_inventory(name, user)
        if before != manifest["restored"]:
            raise RuntimeError("Восстановленные данные не совпадают с проверенным отчётом")
        docker(["psql", "-U", user, "-d", name, "-X", "-q",
                "-v", "ON_ERROR_STOP=1", "-c", cutover_sql(name)], timeout=120)
        after = read_restored_inventory(name, user)
        if any(value != after[key] for key, value in before.items() if key != "notification_statuses"):
            raise RuntimeError("При подготовке изменились рабочие данные")
        old, new = before["notification_statuses"], after["notification_statuses"]
        if (sum(old.values()) != sum(new.values()) or old.get("sent", 0) != new.get("sent", 0)
                or any(new.get(status, 0) for status in ("pending", "sending", "failed"))):
            raise RuntimeError("Не удалось изолировать тестовую очередь уведомлений")
        report = {
            "format": 1,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "database": name, "archive_name": archive.name, "sha256": manifest["sha256"],
            "before": before, "after": after,
            "status": "staging_only_no_services",
        }
        receipt.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(receipt, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(report, file, ensure_ascii=False, indent=2)
            file.write("\n")
        print(f"[STAGE] Создана изолированная БД: {name}")
        print(f"[STAGE] Клиентов: {after['clients']}; подписок: {after['stock_subscriptions']}; "
              f"назначений: {after['product_business_assignments']}; история: {after['product_classification_history']}")
        print(f"[STAGE] Очередь: {old} -> {new}; отправки отключены")
        print(f"[STAGE] Отчёт: {receipt.relative_to(ROOT)}; тестовая и основная БД не изменены")
        print("[STAGE] Эта копия отражает время архива; перед настоящим запуском понадобится новый снимок")
        return report
    except Exception:
        if created:
            # Only the randomly generated database created by this invocation.
            docker(["dropdb", "-U", user, "--force", name])
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Проверенный архив .dump рядом с .manifest.json")
    args = parser.parse_args(argv)
    stage(args.archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
