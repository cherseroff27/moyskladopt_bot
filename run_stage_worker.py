"""Run warehouse sync then queue preparation in a verified local staging database."""
from __future__ import annotations

import argparse
import subprocess
import sys
import time

from run_stage_notifications import load_cutover
from run_stage_stock_sync import ROOT, select_stage
from run_stock_worker import WorkerError, worker_lock


def step(script: str, stage_db: str, mode: str, *, timeout: int) -> None:
    print(f"[STAGE WORKER] {script}: {mode}", flush=True)
    try:
        result = subprocess.run(
            [sys.executable, str(ROOT / script), "--stage-db", stage_db, mode],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkerError(f"Шаг {script} не выполнен: {type(exc).__name__}") from exc
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode:
        raise WorkerError(f"Шаг {script} завершился с кодом {result.returncode}:\n"
                          + "\n".join(output.splitlines()[-25:]))
    for line in result.stdout.splitlines():
        if line.startswith(("[STAGE SYNC]", "[STAGE NOTIFY]")):
            print(line, flush=True)


def cycle(stage_db: str, *, check: bool = False) -> None:
    # A failed sync MUST stop before preparing any notification records.
    step("run_stage_stock_sync.py", stage_db, "--check" if check else "--apply", timeout=300)
    step("run_stage_notifications.py", stage_db, "--check" if check else "--prepare", timeout=120)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage-db", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="Проверить БД и порог без записи и МойСклад")
    mode.add_argument("--once", action="store_true", help="Один цикл GET МойСклад и подготовка очереди")
    mode.add_argument("--loop", action="store_true", help="Постоянные циклы без отправки Telegram")
    parser.add_argument("--interval-minutes", type=int, default=10)
    args = parser.parse_args(argv)
    if not 5 <= args.interval_minutes <= 1440:
        parser.error("--interval-minutes должен быть от 5 до 1440")
    # Validate both receipts locally before starting child processes or connecting.
    select_stage(args.stage_db)
    load_cutover(args.stage_db)
    print(f"[STAGE WORKER] Проверочная БД {args.stage_db}; доставка Telegram отключена", flush=True)
    if args.check:
        cycle(args.stage_db, check=True)
        return 0
    # Different lock from the test worker; one instance for each stage database.
    with worker_lock(root=ROOT / "backups" / "stages" / args.stage_db):
        while True:
            started = time.monotonic()
            cycle(args.stage_db)
            if not args.loop:
                break
            delay = max(0, args.interval_minutes * 60 - (time.monotonic() - started))
            print(f"[STAGE WORKER] Следующий цикл через {delay:.0f} с", flush=True)
            time.sleep(delay)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WorkerError as exc:
        raise SystemExit(f"[STAGE WORKER] Остановлено: {exc}") from exc
