"""Тесты orchestration-слоя; реальные API/БД/Telegram не вызываются."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_PATH = Path(__file__).resolve().parents[1] / "run_stock_worker.py"
SPEC = importlib.util.spec_from_file_location("_ecz_stock_worker_stage5", MODULE_PATH)
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


def fixture_root(folder: Path):
    for name in ("run_stock_notifications.py", "run_warehouse_stock_sync.py"):
        (folder / name).write_text("# fixture\n", encoding="utf-8")
    (folder / ".env").write_text(
        "BOT_TOKEN=123456:abcdefghijklmnopqrstuvwxyz123456\n"
        "DB_USER=bot_user\nDB_PASSWORD=secret\n", encoding="utf-8")
    (folder / ".env.manual").write_text(
        "BOT_TOKEN=654321:abcdefghijklmnopqrstuvwxyz123456\n", encoding="utf-8")
    (folder / ".env.notifications").write_text(
        "TEST_TELEGRAM_IDS=919216205\nSTOCK_NOTIFY_START_AFTER_ID=215\n", encoding="utf-8")
    (folder / ".env.warehouses").write_text(
        f"STOCK_MAIN_STORE_ID={worker.MAIN_STORE_ID}\n"
        f"STOCK_SAMPLE_STORE_ID={worker.SAMPLE_STORE_ID}\n", encoding="utf-8")


class WorkerConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        fixture_root(self.root)

    def test_valid_settings(self):
        self.assertEqual(worker.validate_settings(root=self.root), frozenset({919216205}))

    def test_wrong_sample_store_is_rejected(self):
        p = self.root / ".env.warehouses"
        p.write_text(
            f"STOCK_MAIN_STORE_ID={worker.MAIN_STORE_ID}\n"
            "STOCK_SAMPLE_STORE_ID=d611a07a-e7ba-11ee-0a80-042c0001c751\n", encoding="utf-8")
        with self.assertRaisesRegex(worker.WorkerError, "STOCK_SAMPLE_STORE_ID"):
            worker.validate_settings(root=self.root)

    def test_wrong_main_store_is_rejected(self):
        p = self.root / ".env.warehouses"
        p.write_text(
            "STOCK_MAIN_STORE_ID=d611a07a-e7ba-11ee-0a80-042c0001c751\n"
            f"STOCK_SAMPLE_STORE_ID={worker.SAMPLE_STORE_ID}\n", encoding="utf-8")
        with self.assertRaisesRegex(worker.WorkerError, "STOCK_MAIN_STORE_ID"):
            worker.validate_settings(root=self.root)

    def test_production_bot_cannot_be_used(self):
        (self.root / ".env.manual").write_text(
            "BOT_TOKEN=123456:abcdefghijklmnopqrstuvwxyz123456\n", encoding="utf-8")
        with self.assertRaises(worker.WorkerError):
            worker.validate_settings(root=self.root)

    def test_empty_allowlist_rejected(self):
        (self.root / ".env.notifications").write_text("TEST_TELEGRAM_IDS=\n", encoding="utf-8")
        with self.assertRaises(worker.WorkerError):
            worker.validate_settings(root=self.root)

    def test_more_than_five_recipients_rejected(self):
        (self.root / ".env.notifications").write_text(
            "TEST_TELEGRAM_IDS=1,2,3,4,5,6\n", encoding="utf-8")
        with self.assertRaises(worker.WorkerError):
            worker.validate_settings(root=self.root)

    def test_duplicate_recipient_rejected(self):
        (self.root / ".env.notifications").write_text(
            "TEST_TELEGRAM_IDS=919216205,919216205\n", encoding="utf-8")
        with self.assertRaises(worker.WorkerError):
            worker.validate_settings(root=self.root)

    def test_missing_script_rejected(self):
        (self.root / "run_stock_notifications.py").unlink()
        with self.assertRaisesRegex(worker.WorkerError, "run_stock_notifications.py"):
            worker.validate_settings(root=self.root)

    def test_env_overrides_database_and_removes_polling_bot_token(self):
        with patch.dict("os.environ", {"DB_NAME": "moyskladopt_bot_db", "DB_HOST": "unsafe.remote", "BOT_TOKEN": "oops"}):
            env = worker.safe_subprocess_env(root=self.root)
        self.assertEqual(env["DB_NAME"], worker.TEST_DB)
        self.assertEqual(env["DB_HOST"], "localhost")
        self.assertEqual(env["DB_PORT"], "55432")
        self.assertNotIn("BOT_TOKEN", env)


class WorkerOrchestrationTests(unittest.TestCase):
    def test_run_cycle_order(self):
        with patch.object(worker, "invoke_step") as call:
            worker.run_cycle()
        self.assertEqual([args.args[0] for args in call.call_args_list], ["arrivals", "sync", "prepare", "send"])

    def test_failure_of_sync_aborts_delivery(self):
        with patch.object(worker, "invoke_step", side_effect=[None, worker.WorkerError("API unavailable")]) as call:
            with self.assertRaises(worker.WorkerError):
                worker.run_cycle()
        self.assertEqual([args.args[0] for args in call.call_args_list], ["arrivals", "sync"])

    def test_failure_of_arrival_import_aborts_cycle(self):
        with patch.object(worker, "invoke_step", side_effect=worker.WorkerError("API unavailable")) as call:
            with self.assertRaises(worker.WorkerError):
                worker.run_cycle()
        self.assertEqual([args.args[0] for args in call.call_args_list], ["arrivals"])

    def test_failure_of_prepare_aborts_send(self):
        def step(name, *args, **kwargs):
            if name == "prepare":
                raise worker.WorkerError("database unavailable")
        with patch.object(worker, "invoke_step", side_effect=step) as call:
            with self.assertRaises(worker.WorkerError):
                worker.run_cycle()
        self.assertEqual([args.args[0] for args in call.call_args_list], ["arrivals", "sync", "prepare"])

    def test_preview_does_not_send(self):
        with patch.object(worker, "invoke_step") as call:
            worker.run_cycle(dry_run=True)
        self.assertEqual([args.args[0] for args in call.call_args_list], ["preview", "status"])

    def test_summary_filters_echo_sql(self):
        output = "INFO sqlalchemy.engine.Engine SELECT 1\n[WAREHOUSE] Stock: 2\n[NOTIFY] Queue: {}\n"
        self.assertEqual(worker.summary_lines(output), ["[WAREHOUSE] Stock: 2", "[NOTIFY] Queue: {}"])

    def test_step_uses_current_python_and_timeout(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            fixture_root(root)
            result = type("R", (), {"returncode": 0, "stdout": "[NOTIFY] done\n"})()
            with patch.object(worker.subprocess, "run", return_value=result) as call:
                with patch.object(worker, "safe_subprocess_env", return_value={"DB_NAME": worker.TEST_DB}):
                    worker.invoke_step("status", ["run_stock_notifications.py"], root=root, timeout=15)
            self.assertEqual(call.call_args.args[0][0], sys.executable)
            self.assertEqual(call.call_args.kwargs["timeout"], 15)

    def test_failure_output_exposed(self):
        result = type("R", (), {"returncode": 7, "stdout": "Traceback: bad API\n"})()
        with patch.object(worker.subprocess, "run", return_value=result):
            with patch.object(worker, "safe_subprocess_env", return_value={}):
                with self.assertRaisesRegex(worker.WorkerError, "bad API"):
                    worker.invoke_step("sync", ["run_warehouse_stock_sync.py"], timeout=1)

    def test_second_worker_same_pc_is_rejected(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            with worker.worker_lock(root=root):
                with self.assertRaisesRegex(worker.WorkerError, "уже работает"):
                    with worker.worker_lock(root=root):
                        pass

    def test_check_mode_does_not_launch_processes(self):
        with patch.object(worker, "validate_settings", return_value=frozenset({919216205})):
            with patch.object(worker, "run_cycle") as run:
                self.assertEqual(worker.cli(["--check"]), 0)
        run.assert_not_called()

    def test_once_requires_explicit_send_flag(self):
        with self.assertRaises(SystemExit) as e:
            worker.cli(["--once"])
        self.assertEqual(e.exception.code, 2)

class WorkerTelemetryTests(unittest.TestCase):
    def test_loop_reports_error_and_success_without_changing_send_flow(self):
        from unittest.mock import MagicMock
        reporter = MagicMock()
        with patch.object(worker, "validate_settings", return_value=frozenset({1})), \
                patch("app.core.runtime_status.CycleReporter", return_value=reporter), \
                patch.object(worker, "run_cycle", side_effect=[worker.WorkerError("private"), None]), \
                patch.object(worker.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            self.assertEqual(worker.cli(["--loop", "--enable-test-send"]), 0)
        self.assertEqual(reporter.begin.call_count, 2)
        self.assertEqual([x.args for x in reporter.finish.call_args_list], [("error",), ("ok",)])


if __name__ == "__main__":
    unittest.main()
