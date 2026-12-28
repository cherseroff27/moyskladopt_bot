"""Catalog-only transfer contract: synthetic data, no database or network."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import unittest

import run_production_catalog_export as export


ITEM = "00000000-0000-0000-0000-000000000001"
NOW = "2026-12-27T19:11:00+00:00"


def fixture():
    before = dict(status="new", version=0, business_codes=[], note=None)
    after = dict(status="classified", version=1, business_codes=["bakery"], note="Для хлеба")
    return dict(format=1, source_database=export.TEST_DB_NAME, alembic_revision=export.REVISION,
                created_at_utc=NOW, tables={
        "classification_business_types": [dict(code="bakery", name="Пекарня", assignable=True)],
        "classification_products": [dict(item_id=ITEM, assortment_type="product", name="Мука",
            article=None, group_id=None, group_path="Каталог", archived=False, is_working=True,
            in_catalog=True, last_seen_at=NOW)],
        "product_classification_states": [dict(item_id=ITEM, status="classified", version=1,
            updated_by=17, note="Для хлеба", updated_at=NOW)],
        "product_business_assignments": [dict(item_id=ITEM, business_code="bakery")],
        "product_classification_history": [dict(id=1, item_id=ITEM, version=1, actor_telegram_id=17,
            before_data=before, after_data=after, created_at=NOW)],
    })


class CatalogExportTests(unittest.TestCase):
    def test_roundtrip_only_allowed_tables_preserves_notes_and_history(self):
        payload = fixture()
        raw = export.payload_bytes(payload)
        self.assertEqual(export.verify_bytes(raw), {name: 1 for name in export.TABLES})
        self.assertEqual(json.loads(raw)["payload"], payload)

    def test_no_client_table_or_unexpected_column(self):
        for name in ("clients", "stock_subscriptions", "supply_requests", "stock_items", "stock_notifications"):
            with self.subTest(name=name):
                payload = fixture()
                payload["tables"][name] = []
                with self.assertRaisesRegex(ValueError, "пять разрешённых"):
                    export.payload_bytes(payload)
        payload = fixture()
        payload["tables"]["classification_products"][0]["client_id"] = 99
        with self.assertRaisesRegex(ValueError, "состав столбцов"):
            export.payload_bytes(payload)

    def test_rejects_wrong_database_revision_or_empty_catalog(self):
        for field, value in (("source_database", "moyskladopt_bot_db"), ("alembic_revision", "old"), ("format", 2)):
            with self.subTest(field=field):
                payload = fixture()
                payload[field] = value
                with self.assertRaises(ValueError):
                    export.payload_bytes(payload)
        payload = fixture()
        payload["tables"]["classification_products"] = []
        with self.assertRaisesRegex(ValueError, "Пустой каталог"):
            export.payload_bytes(payload)

    def test_rejects_unknown_assignment_and_duplicate(self):
        payload = fixture()
        payload["tables"]["product_business_assignments"][0]["business_code"] = "missing"
        with self.assertRaisesRegex(ValueError, "неизвестным"):
            export.payload_bytes(payload)
        payload = fixture()
        payload["tables"]["classification_products"] *= 2
        with self.assertRaisesRegex(ValueError, "Дубликат"):
            export.payload_bytes(payload)

    def test_rejects_history_gap_and_mismatch(self):
        payload = fixture()
        payload["tables"]["product_classification_history"] = []
        with self.assertRaisesRegex(ValueError, "неполна"):
            export.payload_bytes(payload)
        payload = fixture()
        payload["tables"]["product_classification_history"][0]["after_data"]["note"] = "Другая заметка"
        with self.assertRaisesRegex(ValueError, "не совпадает"):
            export.payload_bytes(payload)

    def test_retires_old_category_without_losing_historical_assignments(self):
        payload = fixture()
        tables = payload["tables"]
        tables["classification_business_types"] = [
            dict(code="confectionery", name="Кондитерская", assignable=False),
            dict(code="confectionery_production", name="Производство", assignable=True)]
        tables["product_business_assignments"][0]["business_code"] = "confectionery"
        tables["product_classification_history"][0]["after_data"]["business_codes"] = ["confectionery_production"]
        self.assertEqual(export.verify_bytes(export.payload_bytes(payload))["product_business_assignments"], 1)

    def test_rejects_changed_payload_and_duplicate_json_keys(self):
        raw = export.payload_bytes(fixture())
        changed = json.loads(raw)
        changed["payload"]["tables"]["classification_products"][0]["name"] = "Испорчено"
        with self.assertRaisesRegex(ValueError, "сумма"):
            export.verify_bytes(export.canonical(changed))
        with self.assertRaisesRegex(ValueError, "Повторяющийся"):
            export.verify_bytes(b'{"payload":{},"payload":{},"payload_sha256":""}')

    def test_exclusive_write_and_offline_verify_never_connects(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "catalog.json"
            digest = export.write_export(path, fixture())
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
            with self.assertRaises(FileExistsError):
                export.write_export(path, fixture())
            with patch.object(export, "read_catalog", side_effect=AssertionError("network/database accessed")):
                self.assertEqual(export.main(["--verify", str(path)]), 0)

    def test_unclassified_product_and_reset_history_are_valid(self):
        payload = fixture()
        payload["tables"]["product_business_assignments"] = []
        state = payload["tables"]["product_classification_states"][0]
        state.update(status="new", version=2, note=None)
        v1 = payload["tables"]["product_classification_history"][0]
        payload["tables"]["product_classification_history"].append(dict(
            id=2, item_id=ITEM, version=2, actor_telegram_id=17, created_at=NOW,
            before_data=deepcopy(v1["after_data"]),
            after_data=dict(status="new", version=2, business_codes=[], note=None, action="global_reset")))
        self.assertEqual(export.verify_bytes(export.payload_bytes(payload))["product_classification_history"], 2)


class ReadBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def make_mocks(self, *, real_database=export.TEST_DB_NAME, schema_ok=True):
        conn = MagicMock()
        conn.begin.return_value.__aenter__.return_value = conn
        conn.scalar = AsyncMock(return_value=real_database)
        conn.run_sync = AsyncMock(return_value={"ok": schema_ok, "read_only": "on",
            "alembic_current": [export.REVISION], "alembic_head": [export.REVISION]})
        selected = []
        async def execute(query):
            selected.append(query)
            for name in export.TABLES:
                if f'FROM public."{name}"' in query:
                    return SimpleNamespace(scalars=lambda: [json.dumps(row) for row in fixture()["tables"][name]])
            return None
        conn.execute = AsyncMock(side_effect=execute)
        engine = MagicMock()
        engine.url = SimpleNamespace(host="localhost", port=55432, database=export.TEST_DB_NAME)
        engine.connect.return_value.__aenter__.return_value = conn
        engine.dispose = AsyncMock()
        modules = {"run_schema_audit": SimpleNamespace(select_test_database=lambda: None),
                   "sqlalchemy": SimpleNamespace(text=lambda query: query),
                   "app.db.database": SimpleNamespace(engine=engine),
                   "app.db.schema_audit": SimpleNamespace(inspect_schema=lambda conn: {})}
        return engine, conn, selected, modules

    async def test_source_guard_read_only_consistent_snapshot_and_exact_allowlist(self):
        engine, conn, queries, modules = self.make_mocks()
        with patch.dict(sys.modules, modules):
            payload = await export.read_catalog()
        self.assertEqual(export.validate_payload(payload), {name: 1 for name in export.TABLES})
        self.assertEqual(queries[0], "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        self.assertEqual(len(queries), 2+len(export.TABLES))
        for query, (name, (columns, pk)) in zip(queries[2:], export.TABLES.items()):
            self.assertIn(f'FROM public."{name}"', query)
            self.assertNotIn("SELECT *", query)
            for column in columns:
                self.assertIn(f'"{column}"', query)
        engine.dispose.assert_awaited_once()

    async def test_wrong_actual_database_or_schema_fails_before_reading_rows(self):
        for kwargs in ({"real_database": "another_db"}, {"schema_ok": False}):
            with self.subTest(kwargs=kwargs):
                engine, conn, queries, modules = self.make_mocks(**kwargs)
                with patch.dict(sys.modules, modules), self.assertRaises(export.ExportError):
                    await export.read_catalog()
                self.assertEqual(len(queries), 2)
                engine.dispose.assert_awaited_once()

    async def test_wrong_engine_url_fails_before_connect(self):
        engine, conn, queries, modules = self.make_mocks()
        engine.url.database = "moyskladopt_bot_db"
        with patch.dict(sys.modules, modules), self.assertRaises(RuntimeError):
            await export.read_catalog()
        engine.connect.assert_not_called()
        self.assertEqual(queries, [])


if __name__ == "__main__":
    unittest.main()
