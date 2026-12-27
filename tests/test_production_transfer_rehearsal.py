"""A transfer rehearsal may only create and delete its own disposable DB."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import run_production_transfer_rehearsal as rehearsal


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".env").write_text("DB_USER=bot_user\n", encoding="utf-8")
        self.dump = self.root / "copy.dump"
        self.dump.write_bytes(b"PGDMPtest")

    def test_isolated_restore_records_only_counts_then_removes_temporary_database(self):
        expected = {key: 1 for key in rehearsal.TABLES}
        expected.update(alembic_revision="20261204_03", max_stock_event_id=1406,
                        notification_statuses={"sent": 15}, database="ecz_transfer_check_" + "a" * 16)
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args)
            return json.dumps(expected) if args[0] == "psql" else ""

        with patch.object(rehearsal, "ROOT", self.root), \
             patch.object(rehearsal, "uuid4", return_value=SimpleNamespace(hex="a" * 32)), \
             patch.object(rehearsal, "docker", side_effect=fake_docker):
            report = rehearsal.restored_inventory(self.dump)
        self.assertNotIn("database", report)
        self.assertEqual(report["product_classification_history"], 1)
        self.assertEqual([cmd[0] for cmd in commands], ["createdb", "pg_restore", "psql", "dropdb"])
        self.assertEqual(commands[0][-1], commands[-1][-1])
        self.assertTrue(commands[0][-1].startswith("ecz_transfer_check_"))

    def test_restore_failure_still_drops_temporary_database(self):
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args[0])
            if args[0] == "pg_restore":
                raise RuntimeError("restore failed")
            return ""

        with patch.object(rehearsal, "ROOT", self.root), \
             patch.object(rehearsal, "docker", side_effect=fake_docker):
            with self.assertRaisesRegex(RuntimeError, "restore failed"):
                rehearsal.restored_inventory(self.dump)
        self.assertEqual(commands, ["createdb", "pg_restore", "dropdb"])

    def test_cutover_changes_only_isolated_database_before_it_is_removed(self):
        expected = {key: 1 for key in rehearsal.TABLES}
        expected.update(alembic_revision="20261204_03", max_stock_event_id=1430,
                        notification_statuses={"sent": 15, "skipped": 1},
                        database="ecz_transfer_check_" + "b" * 16)
        commands = []

        def fake_docker(args, **kwargs):
            commands.append(args)
            return json.dumps(expected) if args[0] == "psql" and "-At" in args else ""

        with patch.object(rehearsal, "ROOT", self.root), \
             patch.object(rehearsal, "uuid4", return_value=SimpleNamespace(hex="b" * 32)), \
             patch.object(rehearsal, "docker", side_effect=fake_docker):
            rehearsal.restored_inventory(self.dump, prepare_cutover=True)
        self.assertEqual([cmd[0] for cmd in commands], ["createdb", "pg_restore", "psql", "psql", "dropdb"])
        update = commands[2][-1]
        self.assertIn("WHERE status IN ('pending', 'failed', 'sending')", update)
        self.assertIn("current_database() <> 'ecz_transfer_check_" + "b" * 16 + "'", update)
        self.assertIn("stock_arrival_notification_start SET started_at = now()", update)

    def test_existing_archive_or_manifest_aborts_before_backup(self):
        with patch.object(rehearsal, "backup_snapshot") as backup:
            with self.assertRaises(FileExistsError):
                rehearsal.rehearse(self.dump)
            self.dump.unlink()
            self.dump.with_suffix(".manifest.json").write_text("existing")
            with self.assertRaises(FileExistsError):
                rehearsal.rehearse(self.dump)
        backup.assert_not_called()

    def test_manifest_written_only_after_restored_counts_verified(self):
        self.dump.unlink()
        with patch.object(rehearsal, "backup_snapshot", return_value="sha256"), \
             patch.object(rehearsal, "restored_inventory", side_effect=RuntimeError("bad restore")):
            with self.assertRaisesRegex(RuntimeError, "bad restore"):
                rehearsal.rehearse(self.dump)
        self.assertFalse(self.dump.with_suffix(".manifest.json").exists())
