"""Contract checks for D2; never access a real database or external service."""
from copy import deepcopy
import hashlib
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.db import production_safety as safety
import run_production_database as deploy
from run_production_catalog_export import payload_bytes
from tests.test_production_catalog_export import fixture


def prod_url(**changes):
    return SimpleNamespace(**(dict(host=safety.HOST, port=safety.PORT, database=safety.DATABASE,
        username=safety.USER, drivername="postgresql+asyncpg") | changes))


def identity(**changes):
    return dict(database=safety.DATABASE, current_role=safety.USER, login_role=safety.USER,
        marker=safety.MARKER, version_num=180006, superuser=False, create_role=False,
        create_db=False, replication=False, bypass_rls=False, owns_database=True) | changes


class ProductionBoundaryTests(unittest.TestCase):
    def test_exact_url_and_mode(self):
        with patch.dict(os.environ, {safety.MODE:safety.BOOTSTRAP}):
            safety.assert_production_url(prod_url())
            for key, value in (("host","localhost"), ("port",55432),
                               ("database","moyskladopt_bot_test_db"), ("username","postgres"),
                               ("drivername","sqlite")):
                with self.subTest(key=key), self.assertRaises(safety.ProductionSafetyError):
                    safety.assert_production_url(prod_url(**{key:value}))
        with patch.dict(os.environ, {safety.MODE:"runtime"}):
            with self.assertRaises(safety.ProductionSafetyError):
                safety.assert_production_url(prod_url())

    def test_real_db_marker_and_role(self):
        safety.validate_identity(identity())
        for field, value in (("database","other"), ("current_role","wrong"), ("login_role","wrong"),
                             ("marker",None), ("version_num",170000), ("version_num",190000),
                             ("superuser",True), ("create_role",True), ("create_db",True),
                             ("replication",True), ("bypass_rls",True), ("owns_database",False)):
            with self.subTest(field=field), self.assertRaises(safety.ProductionSafetyError):
                safety.validate_identity(identity(**{field:value}))

    def test_standalone_alembic_refused_even_with_mode(self):
        with patch.dict(os.environ, {safety.MODE:safety.BOOTSTRAP}):
            with self.assertRaises(safety.ProductionSafetyError):
                safety.guard_standalone_migration(prod_url())

    def test_local_test_migrations_remain_allowed_by_entry_guard(self):
        conn = SimpleNamespace(engine=SimpleNamespace(url=prod_url(
            host="localhost", port=55432, database="moyskladopt_bot_test_db", username="bot_user")))
        with patch.dict(os.environ, {safety.MODE:""}):
            safety.guard_standalone_migration(conn.engine.url)
            safety.guard_migration_entry(conn, SimpleNamespace(attributes={}))

    def test_missing_or_malformed_config_denies_without_identity_probe(self):
        conn = SimpleNamespace(engine=SimpleNamespace(url=prod_url()))
        with patch.object(safety, "assert_production_connection") as verify:
            for config in (None, SimpleNamespace(), SimpleNamespace(attributes=None),
                           SimpleNamespace(attributes=[])):
                with self.subTest(config=config):
                    self.assertFalse(safety.allows_bootstrap_migration(conn, config))
                    with self.assertRaises(safety.ProductionSafetyError):
                        safety.guard_migration_entry(conn, config)
            verify.assert_not_called()

    def test_frozen_revisions_deny_direct_call_without_alembic_context(self):
        versions = Path(__file__).resolve().parents[1] / "alembic" / "versions"
        paths = (versions / "20261203_01_consolidated_baseline.py",
                 *sorted(versions.glob("20261204_0*.py")))
        self.assertEqual(len(paths), 4)
        for path in paths:
            conn = MagicMock()
            conn.dialect.name = "postgresql"
            context = SimpleNamespace(is_offline_mode=lambda: False)
            op = SimpleNamespace(get_bind=lambda: conn, execute=MagicMock(), bulk_insert=MagicMock())
            modules = {"alembic": SimpleNamespace(context=context, op=op),
                       "sqlalchemy": SimpleNamespace(text=lambda sql: sql)}
            with patch.dict(sys.modules, modules):
                spec = importlib.util.spec_from_file_location("d2_direct_revision", path)
                revision = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(revision)
                for url in (prod_url(), prod_url(database="moyskladopt_bot_db", host="localhost", port=55432),
                            prod_url(database="moyskladopt_bot_test_db", host="remote.example", port=55432),
                            prod_url(database="moyskladopt_bot_test_db", host="localhost", port=5432)):
                    with self.subTest(revision=path.name, url=url):
                        conn.engine.url = url
                        conn.scalar.return_value = url.database
                        with self.assertRaisesRegex(RuntimeError, "restricted to local test"):
                            revision.upgrade()
                conn.execute.assert_not_called()
                op.execute.assert_not_called()
                op.bulk_insert.assert_not_called()

    def test_injected_capability_requires_same_connection(self):
        conn = SimpleNamespace(engine=SimpleNamespace(url=prod_url()))
        config = SimpleNamespace(attributes={safety.PERMIT_KEY:True,"connection":conn})
        self.assertFalse(safety.allows_bootstrap_migration(conn, config))
        with self.assertRaises(safety.ProductionSafetyError):
            safety.guard_migration_entry(conn, config)
        with patch.object(safety,"assert_production_connection") as verify:
            safety.configure_bootstrap_migration(config, conn)
            self.assertTrue(safety.allows_bootstrap_migration(conn, config))
            self.assertFalse(safety.allows_bootstrap_migration(object(), config))
            self.assertEqual(verify.call_count, 2)


class CatalogImportTests(unittest.TestCase):
    def test_verified_input_requires_outer_checksum(self):
        raw = payload_bytes(fixture())
        sha = hashlib.sha256(raw).hexdigest()
        self.assertEqual(deploy.parse_catalog(raw,sha),fixture())
        with self.assertRaises(deploy.BootstrapError):
            deploy.parse_catalog(raw+b" ",sha)

    def test_checksum_is_not_substitute_for_content_validation(self):
        raw = b'{"payload":{},"payload_sha256":""}'
        with self.assertRaises(ValueError):
            deploy.parse_catalog(raw,hashlib.sha256(raw).hexdigest())

    def test_compare_timezone_and_order_but_not_changed_data(self):
        name = "classification_products"
        expected = fixture()["tables"][name]
        actual = deepcopy(expected)
        actual[0]["last_seen_at"] = "2026-12-27T22:11:00+03:00"
        deploy.compare_rows(name,expected,actual)
        actual[0]["name"] = "wrong"
        with self.assertRaises(deploy.BootstrapError):
            deploy.compare_rows(name,expected,actual)

    def test_history_sequence_nonconsecutive_and_empty(self):
        tables = fixture()["tables"]
        tables[deploy.HISTORY][0]["id"] = 145
        self.assertEqual(deploy.next_history_id(tables),146)
        tables[deploy.HISTORY][0]["id"] = 2**63-1
        with self.assertRaises(deploy.BootstrapError):
            deploy.next_history_id(tables)
        tables[deploy.HISTORY] = []
        self.assertEqual(deploy.next_history_id(tables),1)

    def test_identifier_and_bound_parameter_only(self):
        conn = MagicMock()
        sql_module = SimpleNamespace(text=lambda s:s)
        with patch.dict(sys.modules,{"sqlalchemy":sql_module}):
            row = fixture()["tables"]["classification_products"][0]
            row["name"] = "name'); DROP TABLE clients; --"
            deploy.insert_rows(conn,"classification_products",[row])
            statement, params = conn.execute.call_args.args
            self.assertIn("json_populate_recordset",statement)
            self.assertNotIn(row["name"],statement)
            self.assertIn(row["name"],params["rows"])
            with self.assertRaises(deploy.BootstrapError):
                deploy.insert_rows(conn,"clients",[row])
            with self.assertRaises(deploy.BootstrapError):
                deploy.insert_rows(conn,deploy.REFERENCE,[row])
            with self.assertRaises(deploy.BootstrapError):
                deploy.sql_ident('bad"')

    def test_nonempty_schema_is_refused(self):
        conn = MagicMock()
        conn.scalar.return_value = True
        with patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda s:s)}):
            with self.assertRaises(deploy.BootstrapError):
                deploy.assert_fresh_schema(conn)

    def test_non_catalog_data_is_refused_and_never_deleted(self):
        conn = MagicMock()
        conn.scalar.return_value = True
        with patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda s:s)}):
            with self.assertRaisesRegex(deploy.BootstrapError,"clients"):
                deploy.assert_empty_other_tables(conn,{"alembic_version","clients",*deploy.TABLES})
        self.assertIn("SELECT EXISTS",conn.scalar.call_args.args[0])

    def test_bootstrap_no_lock_or_nonempty_never_migrates(self):
        conn = MagicMock()
        conn.in_transaction.return_value = True
        with patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda s:s)}), \
                patch.object(deploy,"migrate_empty") as migrate:
            conn.scalar.return_value = False
            with self.assertRaisesRegex(deploy.BootstrapError,"уже выполняется"):
                deploy.bootstrap_database(conn,fixture()["tables"])
            conn.scalar.return_value = True
            with self.assertRaisesRegex(deploy.BootstrapError,"повторный bootstrap"):
                deploy.bootstrap_database(conn,fixture()["tables"])
            migrate.assert_not_called()

    def test_exact_reference_before_inserting_and_verify_after(self):
        conn = MagicMock()
        conn.scalar.return_value = True
        tables = fixture()["tables"]
        with patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda s:s)}), \
                patch.object(deploy,"assert_fresh_schema") as fresh, \
                patch.object(deploy,"migrate_empty") as migrate, \
                patch.object(deploy,"checked_schema",return_value=set(deploy.TABLES)), \
                patch.object(deploy,"assert_empty_other_tables"), \
                patch.object(deploy,"read_rows",return_value=[]), \
                patch.object(deploy,"insert_rows") as insert, \
                patch.object(deploy,"verify_database") as verify:
            with self.assertRaisesRegex(deploy.BootstrapError,deploy.REFERENCE):
                deploy.bootstrap_database(conn,tables)
            fresh.assert_called_once()
            migrate.assert_called_once()
            insert.assert_not_called()
            verify.assert_not_called()

    def test_sequence_restart_transactional_not_setval(self):
        conn = MagicMock()
        tables = fixture()["tables"]
        with patch.dict(sys.modules,{"sqlalchemy":SimpleNamespace(text=lambda s:s)}):
            deploy.reset_history_sequence(conn,tables)
            self.assertIn("RESTART WITH 2",conn.execute.call_args.args[0])
            self.assertNotIn("setval",conn.execute.call_args.args[0])


class TransactionTests(unittest.IsolatedAsyncioTestCase):
    def setup_engine(self, url):
        conn = MagicMock()
        conn.execute = AsyncMock()
        conn.run_sync = AsyncMock()
        engine = MagicMock(url=url)
        tx = engine.begin.return_value
        tx.__aenter__.return_value = conn
        engine.dispose = AsyncMock()
        modules = {"sqlalchemy":SimpleNamespace(text=lambda s:s),
                   "app.db.database":SimpleNamespace(engine=engine)}
        return engine, tx, conn, modules

    async def test_wrong_url_never_connects(self):
        engine, tx, conn, modules = self.setup_engine(prod_url(host="localhost"))
        with patch.dict(sys.modules,modules), patch.dict(os.environ,{safety.MODE:safety.BOOTSTRAP}):
            with self.assertRaises(safety.ProductionSafetyError):
                await deploy.execute("bootstrap",fixture())
        engine.begin.assert_not_called()

    async def test_verify_read_only_and_result_after_transaction_exit(self):
        engine,tx,conn,modules = self.setup_engine(prod_url())
        conn.run_sync.side_effect = [None,{"counts":{}}]
        with patch.dict(sys.modules,modules), patch.dict(os.environ,{safety.MODE:safety.BOOTSTRAP}):
            self.assertEqual(await deploy.execute("verify",fixture()),{"counts":{}})
        self.assertEqual(conn.execute.call_args_list[0].args[0],
                         "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        self.assertIs(conn.run_sync.call_args.args[0],deploy.verify_database)
        tx.__aexit__.assert_awaited_once()
        engine.dispose.assert_awaited_once()

    async def test_import_exception_leaves_error_for_transaction_rollback(self):
        engine,tx,conn,modules = self.setup_engine(prod_url())
        conn.run_sync.side_effect = [None,deploy.BootstrapError("verification mismatch")]
        with patch.dict(sys.modules,modules), patch.dict(os.environ,{safety.MODE:safety.BOOTSTRAP}):
            with self.assertRaises(deploy.BootstrapError):
                await deploy.execute("bootstrap",fixture())
        self.assertIs(tx.__aexit__.call_args.args[0], deploy.BootstrapError)
        engine.dispose.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
