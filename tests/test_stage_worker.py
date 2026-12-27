"""A staging worker never prepares notifications after failed stock sync."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_stage_notifications as notifications
import run_stage_worker as worker
from run_stock_worker import WorkerError


class StagingWorkerTests(unittest.TestCase):
    def test_failed_sync_cannot_prepare_notifications(self):
        with patch.object(worker, "step", side_effect=WorkerError("warehouse unavailable")) as step:
            with self.assertRaisesRegex(WorkerError, "warehouse unavailable"):
                worker.cycle("ecz_stage_7e6c904ead5a44c0")
        step.assert_called_once_with("run_stage_stock_sync.py", "ecz_stage_7e6c904ead5a44c0",
                                     "--apply", timeout=300)

    def test_check_runs_both_steps_without_writes(self):
        with patch.object(worker, "step") as step:
            worker.cycle("ecz_stage_7e6c904ead5a44c0", check=True)
        self.assertEqual([call.args[2] for call in step.call_args_list], ["--check", "--check"])

    def test_cutover_receipt_must_match_stage_and_fixed_cursor(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "cutover.json"
            with patch.object(notifications, "cutoff_path", return_value=path):
                for payload in (
                    {"format": 1, "database": "moyskladopt_bot_test_db",
                     "status": "staging_only_no_telegram", "max_stock_event_id": 1430},
                    {"format": 1, "database": "ecz_stage_7e6c904ead5a44c0",
                     "status": "staging_only_no_telegram", "max_stock_event_id": True},
                ):
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        notifications.load_cutover("ecz_stage_7e6c904ead5a44c0")
                payload["max_stock_event_id"] = 1430
                path.write_text(json.dumps(payload), encoding="utf-8")
                self.assertEqual(notifications.load_cutover("ecz_stage_7e6c904ead5a44c0"), 1430)


if __name__ == "__main__":
    unittest.main()
