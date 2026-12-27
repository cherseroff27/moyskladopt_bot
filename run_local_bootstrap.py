"""Подготовить локальную тестовую БД, схему, каталог и первый снимок остатков."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import sys
import time

from dotenv import dotenv_values
from run_local_services import child_environment

ROOT = Path(__file__).resolve().parent
TEST_DB = 'moyskladopt_bot_test_db'


def command(args: list[str], *, timeout: int = 180, capture: bool = False) -> str:
    result = subprocess.run(args, cwd=ROOT, timeout=timeout, check=False,
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            env=child_environment())
    if result.returncode:
        # Показываем только собственные краткие сообщения CLI; чужой stderr может
        # содержать URL и токены и остаётся скрытым.
        messages = [line for line in (result.stdout or '').splitlines()
                    if line.startswith(('[SCHEMA]', '[MIGRATE]', '[WAREHOUSE]', '[CLASSIFY]', '[BACKUP]', '[UNITS]', '[ARRIVALS]'))]
        step = Path(args[1]).name if args[0] == sys.executable and len(args) > 1 else Path(args[0]).name
        detail = ('; ' + '; '.join(messages[-3:])) if messages else ''
        raise RuntimeError(f'{step} завершился с кодом {result.returncode}{detail}')
    if capture:
        return (result.stdout or '').strip()
    for line in (result.stdout or '').splitlines():
        if line.startswith(('[SCHEMA]', '[MIGRATE]', '[WAREHOUSE]', '[CLASSIFY]', '[BACKUP]', '[UNITS]', '[ARRIVALS]')):
            print(line, flush=True)
    return ''


def ensure_database() -> None:
    credentials = dotenv_values(ROOT / '.env')
    user = credentials.get('DB_USER')
    if not user:
        raise RuntimeError('В .env отсутствует DB_USER')
    command(['docker', 'compose', 'up', '-d', 'postgres'], timeout=240)
    probe = ['docker', 'compose', 'exec', '-T', 'postgres', 'pg_isready', '-U', user, '-d', 'postgres']
    for _ in range(30):
        if subprocess.run(probe, cwd=ROOT, timeout=10, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env=child_environment()).returncode == 0:
            break
        time.sleep(2)
    else:
        raise RuntimeError('PostgreSQL в Docker не готова за 60 секунд')
    found = command(['docker', 'compose', 'exec', '-T', 'postgres', 'psql', '-U', user,
                     '-d', 'postgres', '-At', '-c',
                     f"SELECT 1 FROM pg_database WHERE datname = '{TEST_DB}'"], capture=True)
    if found not in ('', '1'):
        raise RuntimeError('Неожиданный ответ PostgreSQL на проверку тестовой БД')
    if not found:
        command(['docker', 'compose', 'exec', '-T', 'postgres', 'createdb', '-U', user, TEST_DB])
        print(f'[BOOT] Создана тестовая БД {TEST_DB}', flush=True)


def bootstrap(actor: int) -> None:
    if actor <= 0:
        raise ValueError('Укажите положительный Telegram ID сотрудника')
    print('[BOOT] 1/7 PostgreSQL в Docker и тестовая БД', flush=True)
    ensure_database()
    timestamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup = ROOT / 'backups' / f'before_local_start_{timestamp}.dump'
    print('[BOOT] 2/7 Сверка и миграции схемы (копия перед изменением)', flush=True)
    command([sys.executable, 'run_schema_migrations.py', '--apply', '--backup', str(backup)], timeout=240)
    command([sys.executable, 'run_schema_audit.py'], timeout=60)
    print('[BOOT] 3/7 Загрузка каталога классификации из МойСклад', flush=True)
    command([sys.executable, 'run_product_classification.py', '--actor', str(actor), 'sync', '--apply'], timeout=600)
    print('[BOOT] 4/7 Обновление остатков двух складов', flush=True)
    command([sys.executable, 'run_warehouse_stock_sync.py', '--apply'], timeout=600)
    print('[BOOT] 5/7 Единицы измерения товаров', flush=True)
    command([sys.executable, 'run_stock_unit_sync.py', '--apply'], timeout=300)
    print('[BOOT] 6/7 Точка отсчёта уведомлений о поступлениях', flush=True)
    command([sys.executable, 'run_stock_arrivals_sync.py', '--init-notifications'], timeout=120)
    print('[BOOT] 7/7 Подготовка завершена; теперь запускаются службы', flush=True)
    print('[BOOT] Схема, каталог, остатки, единицы измерения и события подготовлены.', flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--actor', type=int, required=True)
    args = parser.parse_args(argv)
    try:
        bootstrap(args.actor)
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f'[BOOT] Ошибка: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
