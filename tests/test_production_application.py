"""D3a boundary tests: no database, Telegram, web listener or external requests."""
from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.db import production_safety as safety
import run_production_application as app


def url(**changes):
    return SimpleNamespace(**(dict(host=safety.HOST, port=safety.PORT,
        database=safety.DATABASE, username=safety.USER,
        drivername="postgresql+asyncpg") | changes))


class RuntimeBoundaryTests(unittest.TestCase):
    def test_runtime_requires_exact_mode_and_url(self):
        with patch.dict(os.environ, {safety.MODE:safety.RUNTIME}):
            safety.assert_runtime_url(url())
            for key, wrong in (("host", "localhost"), ("port", 55432),
                               ("database", "moyskladopt_bot_test_db"), ("username", "postgres"),
                               ("drivername", "sqlite")):
                with self.subTest(key=key), self.assertRaises(safety.ProductionSafetyError):
                    safety.assert_runtime_url(url(**{key: wrong}))
            with self.assertRaises(safety.ProductionSafetyError):
                safety.assert_production_url(url())
        with patch.dict(os.environ, {safety.MODE:safety.BOOTSTRAP}):
            with self.assertRaises(safety.ProductionSafetyError):
                safety.assert_runtime_url(url())

    def test_runtime_mode_never_grants_migration(self):
        connection = SimpleNamespace(engine=SimpleNamespace(url=url()))
        config = SimpleNamespace(attributes={})
        with patch.dict(os.environ, {safety.MODE:safety.RUNTIME}):
            with self.assertRaises(safety.ProductionSafetyError):
                safety.guard_standalone_migration(url())
            with self.assertRaises(safety.ProductionSafetyError):
                safety.guard_migration_entry(connection, config)
            with self.assertRaises(safety.ProductionSafetyError):
                safety.configure_bootstrap_migration(config, connection)

    def test_runtime_connection_reuses_server_identity_guard(self):
        connection = SimpleNamespace(engine=SimpleNamespace(url=url()))
        with patch.dict(os.environ, {safety.MODE:safety.RUNTIME}), \
                patch.object(safety, "_validate_connection_identity") as verify:
            safety.assert_runtime_connection(connection)
            verify.assert_called_once_with(connection)
            connection.engine.url = url(host="wrong")
            with self.assertRaises(safety.ProductionSafetyError):
                safety.assert_runtime_connection(connection)
            verify.assert_called_once_with(connection)

    def test_external_credentials_are_rejected_without_leaking_value(self):
        with patch.dict(os.environ, {key:"" for key in app.SECRET_ENV}):
            app.assert_no_external_credentials(SimpleNamespace())
            for key in app.SECRET_ENV:
                with self.subTest(key=key), patch.dict(os.environ, {key:"private-secret"}):
                    with self.assertRaisesRegex(app.AppCheckError, "^Проверка образа") as error:
                        app.assert_no_external_credentials(SimpleNamespace())
                    self.assertNotIn("private-secret", str(error.exception))
            with self.assertRaises(app.AppCheckError):
                app.assert_no_external_credentials(SimpleNamespace(bot_token="private-secret"))

    def test_schema_refuses_wrong_revision_or_write_transaction(self):
        connection = object()
        report = {"ok": True, "read_only": "on", "alembic_current": ["20261204_03"]}
        audit = MagicMock(return_value=report)
        with patch.dict(sys.modules, {"app.db.schema_audit":SimpleNamespace(inspect_schema=audit)}), \
                patch.object(app, "assert_runtime_connection"):
            self.assertEqual(app.check_schema(connection), ["20261204_03"])
            for changes in ({"ok": False}, {"read_only": "off"}):
                audit.return_value = report | changes
                with self.assertRaises(app.AppCheckError):
                    app.check_schema(connection)

    def test_required_routes_and_assets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for filename in app.ASSETS:
                (root / filename).write_text("asset", encoding="utf-8")
            routes = [SimpleNamespace(resource=SimpleNamespace(canonical=path)) for path in
                      ("/classification", "/supply-requests", "/registrations", "/system", "/api/me")]
            web = SimpleNamespace(ASSETS=root, build_app=MagicMock(return_value=
                SimpleNamespace(router=SimpleNamespace(routes=lambda: routes))))
            imports = MagicMock(return_value=web)
            app.check_application_imports(imports)
            web.build_app.assert_called_once_with()
            routes.pop()
            with self.assertRaises(app.AppCheckError):
                app.check_application_imports(imports)
            (root / app.ASSETS[0]).unlink()
            with self.assertRaises(app.AppCheckError):
                app.check_assets(root)


class DatabaseCheckTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_precedes_schema_and_disposes(self):
        conn = MagicMock()
        conn.execute = AsyncMock()
        conn.run_sync = AsyncMock(return_value=["20261204_03"])
        engine = MagicMock(url=url())
        engine.dispose = AsyncMock()
        engine.connect.return_value.__aenter__.return_value = conn
        with patch.dict(sys.modules, {"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}), \
                patch.dict(os.environ, {safety.MODE:safety.RUNTIME}):
            self.assertEqual(await app.check_database(engine), ["20261204_03"])
            self.assertEqual(conn.mock_calls, [
                unittest.mock.call.begin(),
                unittest.mock.call.begin().__aenter__(),
                unittest.mock.call.execute("SET TRANSACTION READ ONLY"),
                unittest.mock.call.run_sync(app.check_schema),
                unittest.mock.call.begin().__aexit__(None, None, None),
            ])
        engine.dispose.assert_awaited_once()

    async def test_bad_url_never_connects(self):
        engine = MagicMock(url=url(host="localhost"))
        with patch.dict(sys.modules, {"sqlalchemy":SimpleNamespace(text=lambda sql:sql)}), \
                patch.dict(os.environ, {safety.MODE:safety.RUNTIME}):
            with self.assertRaises(safety.ProductionSafetyError):
                await app.check_database(engine)
        engine.connect.assert_not_called()
