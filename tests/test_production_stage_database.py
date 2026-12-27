"""Staging imports only into a new isolated DB and rolls back failed imports."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run_production_stage_database as staging


class StagingDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".env").write_text("DB_USER=bot_user\n", encoding="utf-8")
        self.archive = self.root / "archive.dump"
        self.archive.write_bytes(b"PGDMPtest")
        self.before = {"alembic_revision": "20261204_03", "clients": 4,
                       "stock_subscriptions": 18, "product_business_assignments": 21,
                       "product_classification_history": 91, "max_stock_event_id": 1430,
                       "notification_statuses": {"sent": 15, "pending": 1}}
        self.after = dict(self.before, notification_statuses={"sent": 15, "skipped": 1})
        self.manifest = {"restored": self.before, "sha256": "digest"}

    def test_isolated_copy_retains_classifications_and_suppresses_old_pending_jobs(self):
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args)
            return ""

        with patch.object(staging, "ROOT", self.root), \
             patch.object(staging, "verify_archive", return_value=self.manifest), \
             patch.object(staging, "uuid4", return_value=SimpleNamespace(hex="a" * 32)), \
             patch.object(staging, "read_restored_inventory", side_effect=[self.before, self.after]), \
             patch.object(staging, "docker", side_effect=fake_docker):
            result = staging.stage(self.archive)
        name = "ecz_stage_" + "a" * 16
        self.assertEqual(result["database"], name)
        self.assertEqual([cmd[0] for cmd in commands], ["createdb", "pg_restore", "psql"])
        self.assertEqual(commands[0][-1], name)
        self.assertTrue((self.root / "backups" / "stages" / (name + ".json")).is_file())
        self.assertEqual(self.after["clients"], self.before["clients"])

    def test_bad_restore_is_removed_without_leaving_receipt(self):
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args[0])
            if args[0] == "pg_restore":
                raise RuntimeError("bad restore")
            return ""

        with patch.object(staging, "ROOT", self.root), \
             patch.object(staging, "verify_archive", return_value=self.manifest), \
             patch.object(staging, "docker", side_effect=fake_docker):
            with self.assertRaisesRegex(RuntimeError, "bad restore"):
                staging.stage(self.archive)
        self.assertEqual(commands, ["createdb", "pg_restore", "dropdb"])
        self.assertFalse((self.root / "backups" / "stages").exists())

    def test_changed_classification_count_cannot_be_committed(self):
        changed = dict(self.before, product_business_assignments=20)
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args[0])
            return ""

        with patch.object(staging, "ROOT", self.root), \
             patch.object(staging, "verify_archive", return_value=self.manifest), \
             patch.object(staging, "read_restored_inventory", return_value=changed), \
             patch.object(staging, "docker", side_effect=fake_docker):
            with self.assertRaisesRegex(RuntimeError, "не совпадают"):
                staging.stage(self.archive)
        self.assertEqual(commands, ["createdb", "pg_restore", "dropdb"])

    def test_arbitrary_database_name_rejected_before_update(self):
        from run_production_transfer_rehearsal import cutover_sql
        for value in ("moyskladopt_bot_db", "moyskladopt_bot_test_db", "ecz_stage_;DROP DATABASE x"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                cutover_sql(value)
