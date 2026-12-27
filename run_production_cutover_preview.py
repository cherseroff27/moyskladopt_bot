"""Verify a prior backup and simulate notification cutover in a disposable DB.

No production connection and no modifications to the test source database.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from run_production_transfer_rehearsal import restored_inventory


def verify_archive(archive: Path) -> dict:
    archive = archive.resolve()
    manifest_path = archive.with_suffix(".manifest.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (manifest.get("format") != 1 or manifest.get("archive_name") != archive.name
            or manifest.get("source_database") != "moyskladopt_bot_test_db"
            or not isinstance(manifest.get("restored"), dict)):
        raise ValueError("Отчёт не соответствует архиву тестовой БД")
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        if stream.read(5) != b"PGDMP":
            raise ValueError("Ожидался архив PostgreSQL")
        stream.seek(0)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != manifest.get("sha256"):
        raise ValueError("Контрольная сумма архива изменилась; восстановление отменено")
    return manifest


def inspect_archive(archive: Path) -> tuple[dict, dict]:
    archive = archive.resolve()
    manifest = verify_archive(archive)
    before = manifest["restored"]
    if before.get("notification_statuses", {}).get("pending", 0) or before.get("notification_statuses", {}).get("sending", 0) or before.get("notification_statuses", {}).get("failed", 0):
        print("[CUTOVER] В архиве есть недоставленные тестовые уведомления; в репетиции они будут отмечены как пропущенные", flush=True)
    after = restored_inventory(archive, prepare_cutover=True)
    for key in before:
        if key == "notification_statuses":
            continue
        if after.get(key) != before[key]:
            raise RuntimeError(f"После репетиции изменилось число или состояние записей: {key}")
    statuses_before, statuses_after = before["notification_statuses"], after["notification_statuses"]
    if (sum(statuses_before.values()) != sum(statuses_after.values())
            or any(statuses_after.get(status, 0) for status in ("pending", "sending", "failed"))
            or statuses_after.get("sent", 0) != statuses_before.get("sent", 0)):
        raise RuntimeError("После репетиции очередь уведомлений в неожиданном состоянии")
    print(f"[CUTOVER] Архив: {archive.name}; SHA-256 совпадает", flush=True)
    print(f"[CUTOVER] Очередь: {statuses_before} -> {statuses_after}; отправленные записи сохранены", flush=True)
    print(f"[CUTOVER] Максимальный ID событий в архиве: {before['max_stock_event_id']}", flush=True)
    print("[CUTOVER] Новый порог уведомлений нужно вычислить ПОСЛЕ начальной синхронизации рабочего контура", flush=True)
    print("[CUTOVER] Репетиция выполнена во временной БД, которая удалена; Telegram не использовался", flush=True)
    return before, after


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="Путь к файлу .dump рядом с .manifest.json")
    args = parser.parse_args(argv)
    inspect_archive(args.archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
