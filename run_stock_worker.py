"""Автономный ТЕСТОВЫЙ обработчик остатков и адресных уведомлений ЕЦЗ.

Отдельный процесс рядом с Telegram polling:
  python run_stock_worker.py --check
  python run_stock_worker.py --dry-run
  python run_stock_worker.py --once --enable-test-send
  python run_stock_worker.py --loop --interval-minutes 10 --enable-test-send

Существующие изолированные CLI запускаются дочерними процессами. Это сохраняет
их ограничения на тестовую PostgreSQL, тестовый Bot API и GET-запросы МойСклад.
Никаких изменений в существующий app/main.py не требуется.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from dotenv import dotenv_values

from app.core.warehouse_identity import WAREHOUSE_IDS

ROOT = Path(__file__).resolve().parent
TEST_DB = "moyskladopt_bot_test_db"
MAIN_STORE_ID = WAREHOUSE_IDS["main"]
SAMPLE_STORE_ID = WAREHOUSE_IDS["sample"]
TOKEN_RE = re.compile(r"^(\d+):[A-Za-z0-9_-]{20,}$")
CHILD_TIMEOUTS = {"sync": 240, "arrivals": 240, "prepare": 90, "send": 120, "preview": 240, "status": 90}


class WorkerError(RuntimeError):
    """Ожидаемая ошибка проверки или отдельного шага."""


def read_env(filename: str, *, root: Path = ROOT) -> dict:
    path = root / filename
    if not path.is_file():
        raise WorkerError(f"Отсутствует {filename}. Проверьте инструкцию установки")
    return dotenv_values(path)


def validate_settings(*, root: Path = ROOT) -> frozenset[int]:
    """Локальная предохранительная проверка; не делает сетевых запросов."""
    for filename in ("run_warehouse_stock_sync.py", "run_stock_notifications.py"):
        if not (root / filename).is_file():
            raise WorkerError(f"Отсутствует {filename}: сначала установите предыдущие этапы")

    production = read_env(".env", root=root)
    manual = read_env(".env.manual", root=root)
    notifications = read_env(".env.notifications", root=root)
    warehouses = read_env(".env.warehouses", root=root)
    watermark_text = (notifications.get("STOCK_NOTIFY_START_AFTER_ID") or "").strip()
    if (not watermark_text or not watermark_text.isascii() or not watermark_text.isdecimal()
            or len(watermark_text) > 19 or int(watermark_text) > 9223372036854775807):
        raise WorkerError(
            "Укажите STOCK_NOTIFY_START_AFTER_ID=<последний id> в .env.notifications "
            "для отсечения исторических складских событий"
        )

    primary = TOKEN_RE.fullmatch((production.get("BOT_TOKEN") or "").strip())
    testing = TOKEN_RE.fullmatch((manual.get("BOT_TOKEN") or "").strip())
    if not primary or not testing or primary.group(1) == testing.group(1):
        raise WorkerError("Тестовый бот должен иметь другой ID и действительный токен")

    raw_ids = [s.strip() for s in (notifications.get("TEST_TELEGRAM_IDS") or "").split(",") if s.strip()]
    if not 1 <= len(raw_ids) <= 5 or any(not s.isascii() or not s.isdecimal() or int(s) <= 0 for s in raw_ids):
        raise WorkerError("В TEST_TELEGRAM_IDS должно быть 1–5 положительных Telegram ID")
    ids = frozenset(int(s) for s in raw_ids)
    if len(ids) != len(raw_ids):
        raise WorkerError("TEST_TELEGRAM_IDS содержит повторения")

    mappings = {
        "STOCK_MAIN_STORE_ID": MAIN_STORE_ID,
        "STOCK_SAMPLE_STORE_ID": SAMPLE_STORE_ID,
    }
    for key, expected in mappings.items():
        value = warehouses.get(key)
        try:
            actual = str(UUID(value)) if value else None
        except (TypeError, ValueError, AttributeError):
            actual = None
        if actual != expected:
            raise WorkerError(f"Неверный {key}. Работа разрешена только с двумя согласованными складами ЕЦЗ")

    if not (production.get("DB_USER") or "") or not (production.get("DB_PASSWORD") or ""):
        raise WorkerError("В .env отсутствуют DB_USER или DB_PASSWORD")
    return ids


def safe_subprocess_env(*, root: Path = ROOT) -> dict[str, str]:
    """Защита от переменных окружения, оставленных в PowerShell."""
    main = read_env(".env", root=root)
    env = os.environ.copy()
    env.update({
        "DB_HOST": "localhost", "DB_PORT": "55432", "DB_NAME": TEST_DB,
        "DB_USER": str(main["DB_USER"]), "DB_PASSWORD": str(main["DB_PASSWORD"]),
    })
    # Токен для МойСклад берётся из основного .env только при чтении остатков.
    # Исполнение самого HTTP-запроса остаётся в проверенном GET-only CLI.
    env.pop("BOT_TOKEN", None)
    return env


def summary_lines(output: str) -> list[str]:
    """Отсекаем многотысячный SQL echo. Полные ошибки покажем при сбое."""
    return [line.strip() for line in output.splitlines()
            if line.lstrip().startswith(("[WAREHOUSE]", "[ARRIVALS]", "[NOTIFY]"))]


def invoke_step(name: str, args: list[str], *, timeout: int, root: Path = ROOT) -> None:
    command = [sys.executable, str(root / args[0]), *args[1:]]
    print(f"[WORKER] Шаг {name}: {' '.join(args)}", flush=True)
    try:
        result = subprocess.run(
            command, cwd=root, env=safe_subprocess_env(root=root),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerError(f"Этап {name}: превышено время выполнения ({timeout} с)") from exc
    except OSError as exc:
        raise WorkerError(f"Этап {name}: не удалось запустить Python: {type(exc).__name__}: {exc}") from exc

    output = result.stdout or ""
    if result.returncode != 0:
        tail = "\n".join(output.splitlines()[-35:])
        raise WorkerError(f"Этап {name} завершился с кодом {result.returncode}.\nПоследние строки вывода:\n{tail}")
    for line in summary_lines(output):
        print(line, flush=True)


def run_cycle(*, dry_run: bool = False, root: Path = ROOT) -> None:
    """Важна последовательность: при ошибке синхронизации рассылка запрещена."""
    if dry_run:
        invoke_step("preview", ["run_warehouse_stock_sync.py"], timeout=CHILD_TIMEOUTS["preview"], root=root)
        invoke_step("status", ["run_stock_notifications.py"], timeout=CHILD_TIMEOUTS["status"], root=root)
    else:
        if (root / "run_stock_arrivals_sync.py").is_file():
            invoke_step("arrivals", ["run_stock_arrivals_sync.py", "--worker", "--days", "2"],
                        timeout=CHILD_TIMEOUTS["arrivals"], root=root)
        invoke_step("sync", ["run_warehouse_stock_sync.py", "--apply"], timeout=CHILD_TIMEOUTS["sync"], root=root)
        invoke_step("prepare", ["run_stock_notifications.py", "--prepare"], timeout=CHILD_TIMEOUTS["prepare"], root=root)
        invoke_step("send", ["run_stock_notifications.py", "--send", "--limit", "5"], timeout=CHILD_TIMEOUTS["send"], root=root)


def lock_path(root: Path = ROOT) -> Path:
    """Уникальный межпроцессный lock для каждого экземпляра проекта на ПК."""
    digest = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"ecz_stock_worker_{digest}.lock"


@contextmanager
def worker_lock(*, root: Path = ROOT):
    """Не даёт запустить две копии воркера на одном компьютере."""
    path = lock_path(root)
    with path.open("a+b") as handle:
        if handle.seek(0, 2) == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise WorkerError("Складской worker уже работает на этом компьютере") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise WorkerError("Складской worker уже работает на этом компьютере") from exc
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Автономная ТЕСТОВАЯ синхронизация и уведомления ЕЦЗ")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Проверить локальные настройки без записи и отправки")
    mode.add_argument("--dry-run", action="store_true", help="Получить снимок и статус без записи и отправки")
    mode.add_argument("--once", action="store_true", help="Один полный цикл")
    mode.add_argument("--loop", action="store_true", help="Повторять полный цикл с интервалом")
    parser.add_argument("--interval-minutes", type=int, default=10, help="Минут между началами циклов (5–1440)")
    parser.add_argument("--enable-test-send", action="store_true", help="Явное разрешение отправки только в TEST_TELEGRAM_IDS")
    args = parser.parse_args(argv)
    if not 5 <= args.interval_minutes <= 1440:
        parser.error("--interval-minutes должен быть в диапазоне 5–1440")
    if (args.once or args.loop) and not args.enable_test_send:
        parser.error("--once/--loop требуют --enable-test-send (только тестовым получателям)")
    if (args.check or args.dry_run) and args.enable_test_send:
        parser.error("--enable-test-send не нужен в режиме проверки")

    try:
        allowed = validate_settings()
        print(f"[WORKER] БД: {TEST_DB}; только localhost:55432", flush=True)
        print(f"[WORKER] Склады: ОСНОВНОЙ склад + Образцовый 2 ФЕНИКС", flush=True)
        print(f"[WORKER] Тестовых получателей: {len(allowed)} (список из .env.notifications)", flush=True)
        if args.check:
            print("[WORKER] Настройки проверены локально. Сетевые подключения НЕ проверялись.")
            return 0
        with worker_lock():
            if args.dry_run:
                run_cycle(dry_run=True)
                print("[WORKER] Предпросмотр завершён. Ничего не отправлено.")
                return 0
            if args.once:
                run_cycle()
                print("[WORKER] Полный цикл выполнен.")
                return 0
            from app.core.runtime_status import CycleReporter
            reporter = CycleReporter("stock", args.interval_minutes)
            counter = 0
            while True:
                counter += 1
                start = time.monotonic()
                reporter.begin()
                print(f"[WORKER] Цикл #{counter} — {datetime.now(timezone.utc).isoformat(timespec='seconds')}", flush=True)
                try:
                    run_cycle()
                    reporter.finish("ok")
                    print(f"[WORKER] Цикл #{counter} успешно завершён.", flush=True)
                except WorkerError as exc:
                    reporter.finish("error")
                    # Fail closed: никакой подготовки и отправки после ошибки синхронизации.
                    print(f"[WORKER] Ошибка цикла #{counter}: {exc}", file=sys.stderr, flush=True)
                elapsed = time.monotonic() - start
                delay = max(0, args.interval_minutes * 60 - elapsed)
                print(f"[WORKER] До следующего цикла: {delay:.0f} с. Остановка: Ctrl+C.", flush=True)
                time.sleep(delay)
    except KeyboardInterrupt:
        print("\n[WORKER] Остановлен пользователем.")
        return 0
    except WorkerError as exc:
        print(f"[WORKER] ОШИБКА: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
