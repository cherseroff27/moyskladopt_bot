"""Verify archive integrity before simulating cutover; never touch source."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import run_production_cutover_preview as preview


class CutoverPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.archive = Path(self.temp.name) / "snapshot.dump"
        self.archive.write_bytes(b"PGDMPtest-data")
        self.before = {"alembic_revision": "20261204_03", "clients": 4,
                       "stock_notifications": 16, "max_stock_event_id": 1430,
                       "notification_statuses": {"sent": 15, "pending": 1}}
        self.manifest = {"format": 1, "archive_name": self.archive.name,
                         "source_database": "moyskladopt_bot_test_db",
                         "restored": self.before, "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest()}
        self.archive.with_suffix(".manifest.json").write_text(json.dumps(self.manifest))

    def test_queue_is_cut_over_only_in_disposable_restore(self):
        after = dict(self.before, notification_statuses={"sent": 15, "skipped": 1})
        with patch.object(preview, "restored_inventory", return_value=after) as restore:
            preview.inspect_archive(self.archive)
        restore.assert_called_once_with(self.archive.resolve(), prepare_cutover=True)

    def test_modified_archive_is_rejected_before_restore(self):
        self.archive.write_bytes(self.archive.read_bytes() + b"modified")
        with patch.object(preview, "restored_inventory") as restore, self.assertRaisesRegex(ValueError, "Контрольная сумма"):
            preview.inspect_archive(self.archive)
        restore.assert_not_called()

    def test_changed_business_data_is_rejected(self):
        after = dict(self.before, clients=3, notification_statuses={"sent": 15, "skipped": 1})
        with patch.object(preview, "restored_inventory", return_value=after), self.assertRaisesRegex(RuntimeError, "clients"):
            preview.inspect_archive(self.archive)
