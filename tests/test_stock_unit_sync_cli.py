"""CLI preflight: reject unsafe connections before SQL or MoySklad requests."""
import importlib
from io import StringIO
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.engine import make_url

from tests.db_safety import TEST_DB_NAME


class StockUnitSyncCLITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        output = patch("sys.stdout", new=StringIO())
        output.start()
        self.addCleanup(output.stop)
        environment = patch.dict(os.environ, {
            "DB_HOST": "localhost", "DB_PORT": "55432", "DB_NAME": TEST_DB_NAME,
            "DB_USER": "unit_user", "DB_PASSWORD": "unit-only",
            "BOT_TOKEN": "", "MOYSKLAD_TOKEN": "", "ADMIN_TELEGRAM_IDS": "",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.cli = importlib.import_module("run_stock_unit_sync")
        self.connection = SimpleNamespace(scalar=AsyncMock(
            side_effect=[TEST_DB_NAME, "stock_product_units"],
        ))
        self.engine = SimpleNamespace(
            url=make_url("postgresql+asyncpg://unit_user:private-fixture@localhost:55432/" + TEST_DB_NAME),
            connect=MagicMock(), dispose=AsyncMock(),
        )
        self.engine.connect.return_value.__aenter__.return_value = self.connection
        self.session = MagicMock()
        self.factory = MagicMock()
        self.factory.return_value.__aenter__.return_value = self.session
        self.scan = SimpleNamespace(scanned=1, uoms=1, labels={"fixture": "кг"})
        self.fetch = AsyncMock(return_value=self.scan)
        self.sync = AsyncMock(return_value=(1, 0))
        self.close = AsyncMock()
        for name, replacement in {
            "engine": self.engine, "async_session_factory": self.factory,
            "fetch_unit_labels": self.fetch, "sync_unit_labels": self.sync,
            "close_moysklad_http_client": self.close,
        }.items():
            patcher = patch.object(self.cli, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_invalid_engine_url_blocks_all_io(self):
        valid = self.engine.url
        for url in (valid.set(host="remote.example"), valid.set(port=5432),
                    valid.set(database="moyskladopt_bot_db")):
            with self.subTest(url=url.render_as_string(hide_password=True)):
                self.engine.url = url
                self.engine.connect.reset_mock()
                self.fetch.reset_mock()
                self.sync.reset_mock()
                self.factory.reset_mock()
                self.connection.scalar.side_effect = [TEST_DB_NAME, "stock_product_units"]
                with self.assertRaises(RuntimeError) as error:
                    await self.cli.main(False)
                self.assertNotIn("private-fixture", str(error.exception))
                self.engine.connect.assert_not_called()
                self.fetch.assert_not_awaited()
                self.sync.assert_not_awaited()
                self.factory.assert_not_called()

    async def test_wrong_actual_database_stops_before_schema_lookup(self):
        self.connection.scalar.side_effect = ["moyskladopt_bot_db", "stock_product_units"]
        with self.assertRaises(RuntimeError):
            await self.cli.main(False)
        self.assertEqual(self.connection.scalar.await_count, 1)
        self.fetch.assert_not_awaited()
        self.sync.assert_not_awaited()
        self.engine.dispose.assert_awaited_once()

    async def test_missing_units_table_blocks_api_fetch(self):
        self.connection.scalar.side_effect = [TEST_DB_NAME, None]
        with self.assertRaisesRegex(RuntimeError, "run_schema_audit.py"):
            await self.cli.main(False)
        self.fetch.assert_not_awaited()
        self.sync.assert_not_awaited()
        self.engine.dispose.assert_awaited_once()

    async def test_preview_preserves_apply_false(self):
        await self.cli.main(False)
        self.fetch.assert_awaited_once_with()
        self.sync.assert_awaited_once_with(self.session, self.scan.labels, apply=False)
        self.close.assert_awaited_once()
        self.engine.dispose.assert_awaited_once()

    async def test_apply_preserves_apply_true(self):
        await self.cli.main(True)
        self.fetch.assert_awaited_once_with()
        self.sync.assert_awaited_once_with(self.session, self.scan.labels, apply=True)
        self.close.assert_awaited_once()
        self.engine.dispose.assert_awaited_once()
