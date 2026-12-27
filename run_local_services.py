"""Локальный автономный запуск тестового бота, склада и интерфейса разметки.

Запускается из корня проекта; все дочерние CLI сохраняют свои ограничения
на тестовую БД, тестовый Telegram и локальный доступ к веб-интерфейсу.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from queue import Empty, Queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / 'logs' / 'local_services'
SECRET = re.compile(r'(ticket=)[A-Za-z0-9_-]+|\b\d{6,}:[A-Za-z0-9_-]{20,}\b')
CHILD_SETTINGS = ('DB_HOST', 'DB_PORT', 'DB_NAME', 'DB_USER', 'DB_PASSWORD',
                  'BOT_TOKEN', 'ADMIN_TELEGRAM_IDS', 'CLASSIFICATION_STAFF_IDS', 'MOYSKLAD_TOKEN')
_last_status_warning = float('-inf')


def scrub(value: str) -> str:
    return SECRET.sub(lambda match: match.group(1) + '[скрыто]' if match.group(1) else '[токен скрыт]', value)


def child_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in CHILD_SETTINGS:
        env.pop(key, None)
    env['PYTHONUNBUFFERED'] = '1'
    return env


def verify_local(actor: int, *, root: Path = ROOT) -> None:
    from dotenv import dotenv_values
    from run_stock_worker import validate_settings
    validate_settings(root=root)
    for script in ('run_manual_bot.py', 'run_classification_web.py', 'run_product_classification.py',
                   'run_test_backup.py', 'run_stock_worker.py', 'run_stock_unit_sync.py',
                   'run_stock_arrivals_sync.py', 'run_product_image_sync.py', 'run_product_thumbnail_server.py'):
        if not (root / script).is_file():
            raise RuntimeError(f'Отсутствует {script}')
    settings = dotenv_values(root / '.env')
    allowed = set()
    for key in ('ADMIN_TELEGRAM_IDS', 'CLASSIFICATION_STAFF_IDS'):
        for value in (settings.get(key) or '').split(','):
            value = value.strip()
            if value:
                if not value.isascii() or not value.isdecimal() or int(value) <= 0:
                    raise RuntimeError(f'Некорректный {key} в .env')
                allowed.add(int(value))
    if actor <= 0 or actor not in allowed:
        raise RuntimeError('Укажите --actor из ADMIN_TELEGRAM_IDS или CLASSIFICATION_STAFF_IDS')
    print('[LOCAL] Настройки и права сотрудника проверены. Сеть и база пока не проверялись.', flush=True)


def resolve_actor(provided: int | None, *, root: Path = ROOT) -> int:
    if provided is not None:
        return provided
    from dotenv import dotenv_values
    settings = dotenv_values(root / '.env')
    values = (settings.get('ADMIN_TELEGRAM_IDS') or '').split(',')
    ids = sorted({int(value.strip()) for value in values if value.strip().isascii() and value.strip().isdecimal()
                  and int(value.strip()) > 0})
    if not ids:
        raise RuntimeError('Для запуска нужен --actor или ADMIN_TELEGRAM_IDS в .env')
    return ids[0]


@contextmanager
def single_instance(root: Path = ROOT):
    path = Path(tempfile.gettempdir()) / ('ecz_local_services_' +
                                         __import__('hashlib').sha256(str(root.resolve()).encode()).hexdigest()[:16] + '.lock')
    with path.open('a+b') as handle:
        if not path.stat().st_size:
            handle.write(b'\0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('Локальные сервисы уже запущены') from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError('Локальные сервисы уже запущены') from exc
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def logger(name: str, runtime: Path):
    runtime.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger('ecz.local.' + name)
    log.setLevel(logging.INFO)
    log.propagate = False
    if not log.handlers:
        handler = RotatingFileHandler(runtime / (name + '.log'), maxBytes=5_000_000,
                                      backupCount=2, encoding='utf-8')
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
        log.addHandler(handler)
    return log


def close_logger(log) -> None:
    """Release log files before a temporary directory is removed on Windows."""
    for handler in list(log.handlers):
        log.removeHandler(handler)
        handler.close()


@dataclass
class Service:
    name: str
    args: tuple[str, ...]
    process: subprocess.Popen | None = None
    failures: int = 0
    retry_at: float = 0
    last_exit: int | None = None
    started_at: str | None = None


def pump(service: Service, runtime: Path) -> None:
    log = logger(service.name, runtime)
    process = service.process
    assert process is not None and process.stdout is not None
    try:
        for line in process.stdout:
            line = line.rstrip('\r\n')
            log.info('%s', scrub(line))
            # Одноразовая локальная ссылка нужна оператору, но не остаётся в файле журнала.
            print(f'[{service.name}] {line if "Локальный вход:" in line else scrub(line)}', flush=True)
    finally:
        process.stdout.close()
        close_logger(log)


def start(service: Service, *, root: Path = ROOT, runtime: Path = RUNTIME,
          clock=time.monotonic) -> None:
    try:
        service.process = subprocess.Popen([sys.executable, *service.args], cwd=root,
                                           env=child_environment(), stdout=subprocess.PIPE,
                                           stderr=subprocess.STDOUT, text=True, encoding='utf-8',
                                           errors='replace', bufsize=1,
                                           creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0,
                                           start_new_session=os.name != 'nt')
        service.started_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
        log = logger('supervisor', runtime)
        try:
            log.info('%s запущен, PID %s', service.name, service.process.pid)
        finally:
            close_logger(log)
        threading.Thread(target=pump, args=(service, runtime), daemon=True).start()
        service.retry_at = 0
        print(f'[LOCAL] {service.name}: PID {service.process.pid}', flush=True)
    except OSError as exc:
        service.process = None
        service.failures += 1
        service.retry_at = clock() + min(120, 5 * 2 ** min(service.failures - 1, 5))
        log = logger('supervisor', runtime)
        try:
            log.error('%s не запущен: %s', service.name, scrub(str(exc)))
        finally:
            close_logger(log)


def watch(service: Service, *, now: float, root: Path = ROOT, runtime: Path = RUNTIME) -> None:
    if service.process is not None:
        code = service.process.poll()
        if code is None:
            return
        service.last_exit = code
        service.process = None
        service.failures += 1
        service.retry_at = now + min(120, 5 * 2 ** min(service.failures - 1, 5))
        log = logger('supervisor', runtime)
        try:
            log.warning('%s завершился с кодом %s; повтор через %.0f с',
                        service.name, code, service.retry_at - now)
        finally:
            close_logger(log)
        print(f'[LOCAL] {service.name}: код {code}; повтор через {service.retry_at - now:.0f} с', flush=True)
    if now >= service.retry_at:
        start(service, root=root, runtime=runtime, clock=lambda: now)


def stop_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False)
        if process.poll() is None:
            process.terminate()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def run_job(name: str, args: tuple[str, ...], *, root: Path, runtime: Path,
            stopping: threading.Event, max_seconds: int = 600) -> bool:
    log = logger(name, runtime)
    log.info('Запуск')
    process = None
    reader = None
    try:
        process = subprocess.Popen([sys.executable, *args], cwd=root, env=child_environment(),
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                   encoding='utf-8', errors='replace', bufsize=1,
                                   creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0,
                                   start_new_session=os.name != 'nt')
        started = time.monotonic()
        lines: Queue[str | None] = Queue()

        def read_output():
            for line in process.stdout:
                lines.put(line.rstrip('\r\n'))
            lines.put(None)

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        stage = 'Запуск подготовки' if name == 'bootstrap' else None
        last_heartbeat = 0.0
        while True:
            try:
                line = lines.get(timeout=0.5)
            except Empty:
                line = ''
            if line is None:
                break
            if line:
                safe = scrub(line)
                log.info('%s', safe)
                if name == 'bootstrap' or line.startswith(('[BACKUP]', '[RESTORE]', '[CLASSIFY]')):
                    print(f'[{name}] {safe}', flush=True)
                if name == 'bootstrap' and line.startswith('[BOOT]'):
                    stage = safe
            if name == 'bootstrap' and time.monotonic() - last_heartbeat >= 2:
                write_bootstrap_status(runtime, stage)
                last_heartbeat = time.monotonic()
            if stopping.is_set() or time.monotonic() - started > max_seconds:
                stop_tree(process)
                log.error('Остановка или превышен лимит времени')
                return False
        process.wait()
        log.info('Код завершения: %s', process.returncode)
        print(f'[LOCAL] {name}: код {process.returncode}', flush=True)
        return process.returncode == 0
    except KeyboardInterrupt:
        if process is not None:
            stop_tree(process)
        raise
    except OSError as exc:
        log.error('%s: %s', type(exc).__name__, scrub(str(exc)))
        print(f'[LOCAL] {name}: {type(exc).__name__}', flush=True)
        return False
    finally:
        if reader is not None:
            reader.join(timeout=2)
        if process is not None and process.stdout is not None:
            process.stdout.close()
        close_logger(log)


def status(runtime: Path = RUNTIME) -> int:
    path = runtime / 'status.json'
    if not path.is_file():
        print('[LOCAL] Нет состояния. Запустите --run.')
        return 1
    snapshot = json.loads(path.read_text(encoding='utf-8'))
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(snapshot['updated_at'])).total_seconds()
    snapshot['supervisor_alive'] = 0 <= age < 30
    print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    healthy = (snapshot['supervisor_alive'] and snapshot.get('phase') == 'running'
               and snapshot['services'] and all(row['running'] for row in snapshot['services'].values()))
    return 0 if healthy else 1


def save_status(runtime: Path, payload: dict) -> bool:
    """Статус вспомогательный: временная блокировка файла не останавливает службы."""
    global _last_status_warning
    temporary = runtime / f'status.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.partial'
    try:
        runtime.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        for attempt in range(6):
            try:
                temporary.replace(runtime / 'status.json')
                return True
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * 2 ** attempt)
    except OSError as exc:
        now = time.monotonic()
        if now - _last_status_warning >= 60:
            print(f'[LOCAL] Не удалось обновить status.json: {type(exc).__name__}; службы продолжают работать.',
                  flush=True)
            _last_status_warning = now
        return False
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def write_bootstrap_status(runtime: Path, stage: str | None) -> None:
    payload = {'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
               'phase': 'bootstrap', 'step': stage, 'services': {}, 'jobs': {}}
    save_status(runtime, payload)


def write_status(services: list[Service], jobs: dict, runtime: Path) -> None:
    payload = {
        'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'phase': 'running' if any(s.process is not None and s.process.poll() is None for s in services) else 'stopped',
        'services': {s.name: {'running': s.process is not None and s.process.poll() is None,
                              'pid': s.process.pid if s.process and s.process.poll() is None else None,
                              'last_exit': s.last_exit, 'restarts': s.failures, 'started_at': s.started_at} for s in services},
        'jobs': {name: {'last_success': value['last_success'], 'last_result': value['last_result'],
                        'running': value['future'] is not None, 'interval_hours': value['hours']}
                 for name, value in jobs.items()},
    }
    save_status(runtime, payload)


def shutdown(services: list[Service]) -> None:
    for service in services:
        if service.process is not None and service.process.poll() is None:
            stop_tree(service.process)


def supervise(actor: int, *, interval: int, catalog_hours: int, backup_hours: int,
              root: Path = ROOT, runtime: Path = RUNTIME) -> None:
    verify_local(actor, root=root)
    services = [Service('bot', ('run_manual_bot.py',)),
                Service('stock', ('run_stock_worker.py', '--loop', '--interval-minutes', str(interval),
                                  '--enable-test-send')),
                Service('images', ('run_product_image_sync.py', '--loop', '--interval-minutes', '10')),
                Service('web', ('run_classification_web.py', '--actor', str(actor)))]
    from dotenv import dotenv_values
    media = dotenv_values(root / '.env')
    if ((media.get('PRODUCT_THUMBNAIL_BASE_URL') or '').strip()
            and (media.get('PRODUCT_THUMBNAIL_MODE') or 'local').strip() == 'local'):
        services.append(Service('thumbnails', ('run_product_thumbnail_server.py',)))
    jobs = {'catalog': {'hours': catalog_hours, 'next': time.monotonic() + catalog_hours * 3600,
                        'future': None,
                        'last_success': None, 'last_result': None},
            'backup': {'hours': backup_hours, 'next': 0.0, 'future': None,
                       'last_success': None, 'last_result': None}}
    runtime.mkdir(parents=True, exist_ok=True)
    stopping = threading.Event()
    with single_instance(root), ThreadPoolExecutor(max_workers=2) as pool:
        try:
            print('[LOCAL] Подготовка Docker, БД и данных МойСклад. Остановка Ctrl+C.', flush=True)
            while not run_job('bootstrap', ('run_local_bootstrap.py', '--actor', str(actor)),
                              root=root, runtime=runtime, stopping=stopping, max_seconds=1800):
                print('[LOCAL] Подготовка не завершена. Повтор через 60 секунд.', flush=True)
                for _ in range(30):
                    write_bootstrap_status(runtime, 'Ожидание повторной попытки подготовки')
                    time.sleep(2)
            # Успешный bootstrap уже выполнил синхронизацию каталога.
            jobs['catalog']['last_success'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
            jobs['catalog']['last_result'] = 'OK'
            jobs['catalog']['next'] = time.monotonic() + catalog_hours * 3600
            print('[LOCAL] Сервисы тестового бота; остановка Ctrl+C.', flush=True)
            while True:
                now = time.monotonic()
                for service in services:
                    watch(service, now=now, root=root, runtime=runtime)
                for name, job in jobs.items():
                    future = job['future']
                    if future is not None and future.done():
                        success = future.result()
                        job['last_result'] = 'OK' if success else 'ERROR'
                        if success:
                            job['last_success'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
                        job['next'] = now + (job['hours'] * 3600 if success else 600)
                        job['future'] = None
                    if job['future'] is None and now >= job['next']:
                        if name == 'catalog':
                            args = ('run_product_classification.py', '--actor', str(actor), 'sync', '--apply')
                        else:
                            filename = datetime.now(timezone.utc).strftime('auto_test_%Y%m%d_%H%M%S_%f.dump')
                            args = ('run_test_backup.py', '--output', str(root / 'backups' / filename), '--verify')
                        job['future'] = pool.submit(run_job, name, args, root=root, runtime=runtime,
                                                    stopping=stopping)
                write_status(services, jobs, runtime)
                time.sleep(2)
        except KeyboardInterrupt:
            print('[LOCAL] Остановка сервисов.', flush=True)
        finally:
            stopping.set()
            shutdown(services)
            write_status(services, jobs, runtime)


def cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--run', action='store_true')
    mode.add_argument('--status', action='store_true')
    parser.add_argument('--actor', type=int)
    parser.add_argument('--enable-test-send', action='store_true', help='Разрешить штатные отправки тестовому списку')
    parser.add_argument('--interval-minutes', type=int, default=10)
    parser.add_argument('--catalog-hours', type=int, default=6)
    parser.add_argument('--backup-hours', type=int, default=24)
    args = parser.parse_args(argv)
    if args.status:
        return status()
    if not 5 <= args.interval_minutes <= 1440 or not 1 <= args.catalog_hours <= 168 or not 1 <= args.backup_hours <= 168:
        parser.error('Интервалы: склад 5–1440 минут, каталог и копия 1–168 часов')
    if args.run and not args.enable_test_send:
        parser.error('--run требует --enable-test-send (только TEST_TELEGRAM_IDS)')
    if args.check and args.enable_test_send:
        parser.error('--check не отправляет сообщения')
    try:
        actor = resolve_actor(args.actor)
        if args.check:
            verify_local(actor)
        else:
            supervise(actor, interval=args.interval_minutes, catalog_hours=args.catalog_hours,
                      backup_hours=args.backup_hours)
        return 0
    except (RuntimeError, ValueError) as exc:
        print(f'[LOCAL] Ошибка: {scrub(str(exc))}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(cli())
