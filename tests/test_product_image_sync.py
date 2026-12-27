"""Настройки загрузки фото допускают только отдельного тестового бота и канал."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import run_product_image_sync as sync

PROD = "123456:" + "a" * 25
TEST = "654321:" + "b" * 25


class ImageSyncConfigTests(unittest.TestCase):
    def test_once_returns_failure_if_item_download_failed(self):
        with patch.object(sync, "configure", return_value=None), \
                patch.object(sync, "sync_once", AsyncMock(return_value={"errors": 1})):
            self.assertEqual(sync.main(["--once", "--query", "Моцарелла"]), 1)

    def test_test_bot_and_private_channel_are_required_for_upload(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sync, "ROOT", Path(folder)), \
                patch.dict("os.environ", {}, clear=True):
            root = Path(folder)
            (root / ".env").write_text(
                f"BOT_TOKEN={PROD}\nMOYSKLAD_TOKEN=read-token\nDB_USER=user\nDB_PASSWORD=password\n")
            (root / ".env.manual").write_text(
                f"BOT_TOKEN={TEST}\nTELEGRAM_MEDIA_CHAT_ID=-1001234567890\n")
            self.assertEqual(sync.configure(), -1001234567890)
            self.assertEqual(__import__("os").environ["DB_NAME"], sync.TEST_DB)
            (root / ".env.manual").write_text(f"BOT_TOKEN={PROD}\n")
            with self.assertRaisesRegex(RuntimeError, "отдельный"):
                sync.configure()

    def test_user_id_cannot_be_used_as_media_chat(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(sync, "ROOT", Path(folder)):
            root = Path(folder)
            (root / ".env").write_text(
                f"BOT_TOKEN={PROD}\nMOYSKLAD_TOKEN=read-token\nDB_USER=user\nDB_PASSWORD=password\n")
            (root / ".env.manual").write_text(
                f"BOT_TOKEN={TEST}\nTELEGRAM_MEDIA_CHAT_ID=1642569912\n")
            with self.assertRaisesRegex(RuntimeError, "приватного канала"):
                sync.configure()

    def test_loop_reports_partial_result_and_exception_without_credentials(self):
        from unittest.mock import MagicMock
        reporter = MagicMock()
        stats = {"errors": 2, "published": 1}
        with patch.object(sync, "configure", return_value=None), \
                patch("app.core.runtime_status.CycleReporter", return_value=reporter), \
                patch.object(sync, "sync_once", AsyncMock(side_effect=[stats, RuntimeError("private")])), \
                patch.object(sync.time, "sleep", side_effect=[None, None, KeyboardInterrupt]):
            self.assertEqual(sync.main(["--loop"]), 0)
        self.assertEqual(reporter.begin.call_count, 2)
        self.assertEqual([x.args for x in reporter.finish.call_args_list], [("partial", stats), ("error",)])
