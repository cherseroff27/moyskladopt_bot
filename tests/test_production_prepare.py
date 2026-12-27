"""The production preparation step must never reuse the test bot or test DB."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_production_prepare as prepare


class ProductionPreparationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / ".env.production"
        self.values = {
            "DB_HOST": "postgres", "DB_PORT": "5432", "DB_NAME": "moyskladopt_bot_db",
            "DB_USER": "bot_user", "DB_PASSWORD": "private-password",
            "BOT_TOKEN": "111111:abcdefghijklmnopqrstuvwxyz", "MOYSKLAD_TOKEN": "private-ms-token",
            "ADMIN_TELEGRAM_IDS": "17", "CLASSIFICATION_STAFF_IDS": "17,42",
            "STOCK_MAIN_STORE_ID": "597d79fe-a94b-11ed-0a80-0e7e001434de",
            "STOCK_SAMPLE_STORE_ID": "381130f4-5c06-11f1-0a80-0caf00173abd",
        }

    def check(self):
        self.config.write_text("\n".join(f"{key}={value}" for key, value in self.values.items()), encoding="utf-8")
        with patch.object(prepare, "ROOT", Path(self.temp.name)):
            return prepare.check_configuration(self.config)

    def test_valid_configuration_uses_separate_database(self):
        self.assertEqual(self.check()["DB_NAME"], "moyskladopt_bot_db")

    def test_test_database_is_rejected(self):
        self.values["DB_NAME"] = "moyskladopt_bot_test_db"
        with self.assertRaisesRegex(ValueError, "отдельную рабочую БД"):
            self.check()

    def test_test_bot_is_rejected_even_when_token_secret_differs(self):
        (Path(self.temp.name) / ".env.manual").write_text(
            "BOT_TOKEN=111111:ABCDEFGHIJKLMNOPQRSTUVWXYZ\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "тестовому боту"):
            self.check()

    def test_missing_secret_and_duplicate_staff_are_rejected(self):
        self.values["DB_PASSWORD"] = ""
        with self.assertRaisesRegex(ValueError, "DB_PASSWORD"):
            self.check()
        self.values["DB_PASSWORD"] = "private-password"
        self.values["CLASSIFICATION_STAFF_IDS"] = "17,17"
        with self.assertRaisesRegex(ValueError, "Повторяющиеся"):
            self.check()

    def test_wrong_warehouse_is_rejected(self):
        self.values["STOCK_SAMPLE_STORE_ID"] = self.values["STOCK_MAIN_STORE_ID"]
        with self.assertRaisesRegex(ValueError, "согласованным складом"):
            self.check()

    def test_config_check_never_calls_database_inventory(self):
        self.check()
        with patch.object(prepare, "test_data_inventory", side_effect=AssertionError("database accessed")):
            self.assertEqual(prepare.main(["--check-config", "--config", str(self.config)]), 0)
