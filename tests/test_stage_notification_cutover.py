"""The staging notification baseline is one-time and never sends messages."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.engine import make_url

import run_stage_notification_cutover as cutover


class StagingCutoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "point.json"
        self.name = "ecz_stage_7e6c904ead5a44c0"
        self.receipt = {"after": {"product_business_assignments": 21,
                                   "product_classification_history": 91}}
        self.conn = SimpleNamespace(
            scalar=AsyncMock(side_effect=[self.name, 21, 91, 2, 0, 1430, 2]),
            execute=AsyncMock(),
        )
        self.engine = SimpleNamespace(
            url=make_url("postgresql+asyncpg://bot:password@localhost:55432/" + self.name),
            begin=MagicMock(), dispose=AsyncMock(),
        )
        self.engine.begin.return_value.__aenter__ = AsyncMock(return_value=self.conn)
        self.engine.begin.return_value.__aexit__ = AsyncMock(return_value=False)

    async def test_apply_records_cursor_and_clears_contact_dates_only_in_stage(self):
        with patch("app.db.database.engine", self.engine), patch.object(cutover, "cutoff_path", return_value=self.path), \
             patch.object(cutover, "ROOT", Path(self.temp.name)):
            result = await cutover.baseline(self.name, self.receipt, apply=True)
        self.assertEqual(result["max_stock_event_id"], 1430)
        self.assertEqual(json.loads(self.path.read_text())["status"], "staging_only_no_telegram")
        self.assertEqual(self.conn.execute.await_count, 2)

    async def test_check_is_read_only_and_creates_no_cutover_file(self):
        with patch("app.db.database.engine", self.engine), patch.object(cutover, "cutoff_path", return_value=self.path):
            await cutover.baseline(self.name, self.receipt, apply=False)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.conn.execute.await_count, 2)
        self.assertIn("READ ONLY", str(self.conn.execute.call_args_list[0].args[0]))

    async def test_existing_cursor_fails_before_connecting(self):
        self.path.write_text("existing")
        with patch("app.db.database.engine", self.engine), patch.object(cutover, "cutoff_path", return_value=self.path):
            with self.assertRaises(FileExistsError):
                await cutover.baseline(self.name, self.receipt, apply=True)
        self.engine.begin.assert_not_called()

    async def test_pending_notifications_block_cutover(self):
        self.conn.scalar.side_effect = [self.name, 21, 91, 2, 1]
        with patch("app.db.database.engine", self.engine), patch.object(cutover, "cutoff_path", return_value=self.path):
            with self.assertRaisesRegex(RuntimeError, "недоставленные"):
                await cutover.baseline(self.name, self.receipt, apply=True)
        self.assertFalse(self.path.exists())
