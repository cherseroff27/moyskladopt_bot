"""Staging sync cannot be pointed at the existing test or production database."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import run_stage_stock_sync as stage


class StagingStockSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.name = "ecz_stage_7e6c904ead5a44c0"
        folder = self.root / "backups" / "stages"
        folder.mkdir(parents=True)
        (folder / (self.name + ".json")).write_text(json.dumps({
            "format": 1, "database": self.name, "status": "staging_only_no_services",
            "after": {"product_business_assignments": 21, "product_classification_history": 91},
        }), encoding="utf-8")

    def test_only_a_database_with_its_own_staging_receipt_is_accepted(self):
        self.assertEqual(stage.stage_receipt(self.name, root=self.root)["database"], self.name)
        for forbidden in ("moyskladopt_bot_db", "moyskladopt_bot_test_db", "ecz_stage_;DROP"):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                stage.stage_receipt(forbidden, root=self.root)
        with self.assertRaises(FileNotFoundError):
            stage.stage_receipt("ecz_stage_" + "f" * 16, root=self.root)

    def test_mismatched_receipt_rejected(self):
        receipt = self.root / "backups" / "stages" / (self.name + ".json")
        receipt.write_text(json.dumps({"format": 1, "database": "moyskladopt_bot_db",
                                       "status": "staging_only_no_services", "after": {}}))
        with self.assertRaisesRegex(ValueError, "подтверждённого отчёта"):
            stage.stage_receipt(self.name, root=self.root)

    def test_cli_check_cannot_launch_apply(self):
        receipt = stage.stage_receipt(self.name, root=self.root)
        with patch.object(stage, "select_stage", return_value=receipt), \
             patch.object(stage, "run", new_callable=AsyncMock) as run:
            self.assertEqual(stage.main(["--stage-db", self.name, "--check"]), 0)
        run.assert_awaited_once_with(self.name, receipt, apply=False)

    def test_cli_requires_explicit_mode(self):
        with self.assertRaises(SystemExit) as result:
            stage.main(["--stage-db", self.name])
        self.assertEqual(result.exception.code, 2)
