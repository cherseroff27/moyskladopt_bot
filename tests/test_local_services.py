"""Локальный запуск проверяется без обращения к Docker, Telegram и МойСклад."""
import tempfile
import threading
import unittest
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run_local_services as local
import run_local_bootstrap as bootstrap
import run_verify_test_backup as restore


class LocalServicesTests(unittest.TestCase):
    def test_windows_launcher_uses_cmd_safe_encoding_and_line_endings(self):
        source = (Path(__file__).resolve().parents[1] / 'start_local_bot.cmd').read_bytes()
        self.assertTrue(source.isascii())
        self.assertIn(b'\r\n', source)
        self.assertNotIn(b'\r\r\n', source)
        self.assertNotIn(b'\n', source.replace(b'\r\n', b''))
        self.assertIn(b'run_local_services.py --run --enable-test-send', source)

    def test_inherited_secrets_and_database_overrides_are_removed(self):
        with patch.dict('os.environ', {'BOT_TOKEN': 'override', 'DB_NAME': 'wrong',
                                        'MOYSKLAD_TOKEN': 'override', 'PATH': 'keep'}):
            env = local.child_environment()
        self.assertNotIn('BOT_TOKEN', env)
        self.assertNotIn('DB_NAME', env)
        self.assertNotIn('MOYSKLAD_TOKEN', env)
        self.assertEqual(env['PATH'], 'keep')

    def test_temporary_login_ticket_only_appears_in_console(self):
        self.assertEqual(local.scrub('http://127.0.0.1:8765/dev-login?ticket=abc_DEF-123'),
                         'http://127.0.0.1:8765/dev-login?ticket=[скрыто]')
        self.assertEqual(local.scrub('bot 123456:abcdefghijklmnopqrstuvwxyz123456'), 'bot [токен скрыт]')

    def test_second_supervisor_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with local.single_instance(root):
                with self.assertRaisesRegex(RuntimeError, 'уже запущены'):
                    with local.single_instance(root):
                        pass

    def test_restart_is_delayed_after_child_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            service = local.Service('bot', ('run_manual_bot.py',),
                                    process=SimpleNamespace(poll=lambda: 2), failures=0)
            with patch.object(local, 'start') as start:
                local.watch(service, now=100.0, runtime=Path(folder))
                local.watch(service, now=103.0, runtime=Path(folder))
                start.assert_not_called()
                local.watch(service, now=105.0, runtime=Path(folder))
                start.assert_called_once()
            self.assertEqual(service.last_exit, 2)
            self.assertFalse(logging.getLogger('ecz.local.supervisor').handlers)

    def test_failed_background_job_does_not_report_success(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(local.subprocess, 'Popen') as spawn:
            spawn.return_value.communicate.return_value = ('upstream unavailable', None)
            spawn.return_value.returncode = 1
            result = local.run_job('catalog', ('run_product_classification.py',),
                                   root=Path(folder), runtime=Path(folder), stopping=threading.Event())
            self.assertFalse(result)
            self.assertFalse(logging.getLogger('ecz.local.catalog').handlers)

    def test_bootstrap_progress_is_printed_while_child_is_still_running(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'slow.py').write_text(
                "from pathlib import Path\nimport time\nprint('[BOOT] Первый этап', flush=True)\n"
                "while not Path('continue.flag').exists(): time.sleep(.02)\n")
            seen = threading.Event()
            outcome = []

            def observe(*args, **kwargs):
                if '[BOOT] Первый этап' in str(args[0]):
                    seen.set()

            with patch.object(local, 'print', observe, create=True):
                thread = threading.Thread(target=lambda: outcome.append(local.run_job(
                    'bootstrap', ('slow.py',), root=root, runtime=root / 'logs',
                    stopping=threading.Event(), max_seconds=5)))
                thread.start()
                try:
                    self.assertTrue(seen.wait(timeout=3))
                    self.assertTrue(thread.is_alive())
                finally:
                    (root / 'continue.flag').touch()
                    thread.join(timeout=3)
            self.assertEqual(outcome, [True])
            self.assertFalse(logging.getLogger('ecz.local.bootstrap').handlers)

    def test_check_does_not_start_services(self):
        with patch.object(local, 'verify_local') as verify, patch.object(local, 'supervise') as run:
            self.assertEqual(local.cli(['--check', '--actor', '123']), 0)
        verify.assert_called_once_with(123)
        run.assert_not_called()

    def test_one_click_uses_configured_admin_without_extra_prompt(self):
        with patch('dotenv.dotenv_values', return_value={'ADMIN_TELEGRAM_IDS': '42,17'}):
            self.assertEqual(local.resolve_actor(None), 17)

    def test_run_requires_explicit_test_send_flag(self):
        with self.assertRaises(SystemExit) as result:
            local.cli(['--run', '--actor', '123'])
        self.assertEqual(result.exception.code, 2)

    def test_bootstrap_initializes_schema_and_catalog_before_stock(self):
        with patch.object(bootstrap, 'ensure_database') as database, patch.object(bootstrap, 'command') as cmd:
            bootstrap.bootstrap(123)
        database.assert_called_once()
        commands = [call.args[0] for call in cmd.call_args_list]
        self.assertEqual([parts[1] for parts in commands],
                         ['run_schema_migrations.py', 'run_schema_audit.py',
                          'run_product_classification.py', 'run_warehouse_stock_sync.py',
                          'run_stock_unit_sync.py', 'run_stock_arrivals_sync.py'])
        self.assertEqual(commands[0][2:4], ['--apply', '--backup'])
        self.assertEqual(commands[2][-2:], ['sync', '--apply'])

    def test_bootstrap_does_not_create_database_after_failed_docker_start(self):
        with patch.object(bootstrap, 'dotenv_values', return_value={'DB_USER': 'bot_user'}), \
                patch.object(bootstrap, 'command', side_effect=RuntimeError('Docker недоступен')) as cmd:
            with self.assertRaisesRegex(RuntimeError, 'Docker'):
                bootstrap.ensure_database()
        cmd.assert_called_once()

    def test_backup_verification_uses_disposable_database_even_on_restore_error(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'snapshot.dump'
            path.write_bytes(b'PGDMPtest')
            with patch.object(restore, 'dotenv_values', return_value={'DB_USER': 'bot_user'}), \
                    patch.object(restore, 'docker', side_effect=['', RuntimeError('restore failed'), '']) as docker:
                with self.assertRaisesRegex(RuntimeError, 'restore failed'):
                    restore.verify(path)
            commands = [call.args[0] for call in docker.call_args_list]
            self.assertEqual([command[0] for command in commands], ['createdb', 'pg_restore', 'dropdb'])
            self.assertTrue(commands[0][-1].startswith('ecz_restore_check_'))
            self.assertEqual(commands[0][-1], commands[2][-1])

    def test_backup_verification_rejects_bad_archive_before_docker(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(restore, 'docker') as docker:
            path = Path(folder) / 'bad.dump'
            path.write_bytes(b'wrong')
            with self.assertRaisesRegex(ValueError, 'custom-формате'):
                restore.verify(path)
            docker.assert_not_called()

    def test_status_does_not_claim_dead_supervisor_is_healthy(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'status.json'
            path.write_text(json.dumps({'updated_at': (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
                                        'services': {'bot': {'running': True}}, 'jobs': {}}))
            self.assertEqual(local.status(Path(folder)), 1)

    def test_status_shows_bootstrap_stage_without_claiming_bot_is_ready(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            local.write_bootstrap_status(runtime, '[BOOT] 3/7 Загрузка каталога')
            with patch.object(local, 'print') as output:
                self.assertEqual(local.status(runtime), 1)
            self.assertIn('3/7', output.call_args.args[0])

    def test_windows_file_lock_does_not_stop_services(self):
        with tempfile.TemporaryDirectory() as folder:
            runtime = Path(folder)
            target = runtime / 'status.json'
            target.write_text('{"previous": true}', encoding='utf-8')
            with patch.object(Path, 'replace', side_effect=PermissionError(13, 'Access denied')), \
                    patch.object(local, 'print', create=True) as output:
                self.assertFalse(local.save_status(runtime, {'phase': 'running'}))
            self.assertEqual(target.read_text(encoding='utf-8'), '{"previous": true}')
            self.assertIn('службы продолжают работать', output.call_args.args[0])
            self.assertFalse(list(runtime.glob('*.partial')))

    def test_temporary_file_lock_is_retried_and_status_is_updated(self):
        with tempfile.TemporaryDirectory() as folder:
            original = Path.replace
            attempts = 0

            def replace(path, target):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise PermissionError(13, 'Access denied')
                return original(path, target)

            with patch.object(Path, 'replace', replace):
                self.assertTrue(local.save_status(Path(folder), {'phase': 'running'}))
            self.assertEqual(attempts, 3)
            self.assertEqual(json.loads((Path(folder) / 'status.json').read_text())['phase'], 'running')
