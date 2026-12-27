"""Полнота метаданных C1, наследование модификаций и границы административного CLI."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
from sqlalchemy.engine import make_url

from app.integrations.moysklad import classification_catalog as source
from app.services.product_classification_service import normalize_product


def reference(kind, item_id):
    return {'meta': {'href': f'https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{item_id}', 'type': kind}}


def product(item_id=None, kind='product', **kwargs):
    return dict(id=item_id or str(uuid4()), meta={'type': kind}, name='Товар', archived=False, **kwargs)


class ClassificationCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_paginator_accepts_catalog_limits_and_rejects_incomplete_snapshot(self):
        from app.integrations.moysklad import purchase_history
        folder_id = str(uuid4())
        row = product(productFolder=reference('productfolder', folder_id))
        folder = {'id': folder_id, 'pathName': '', 'name': 'Сыры'}
        with patch.object(purchase_history, '_get_json', AsyncMock(side_effect=[
                {'meta': {'size': 1}, 'rows': [row]}, {'meta': {'size': 1}, 'rows': [folder]},
        ])) as get, patch.object(source, 'close_moysklad_http_client', AsyncMock()):
            data = await source.fetch_classification_catalog()
        self.assertEqual(data[0].group_path, 'Сыры')
        self.assertEqual(get.await_count, 2)
        with patch.object(purchase_history, '_get_json', AsyncMock(return_value={
                'meta': {'size': 2}, 'rows': [row],
        })), patch.object(source, 'close_moysklad_http_client', AsyncMock()):
            with self.assertRaisesRegex(RuntimeError, 'Неполная страница'):
                await source.fetch_classification_catalog()

    async def test_complete_metadata_and_parent_group_archive_inheritance_without_expand(self):
        parent_id, child_id, folder_id = str(uuid4()), str(uuid4()), str(uuid4())
        parent = product(parent_id, productFolder=reference('productfolder', folder_id))
        parent['archived'] = True
        child = product(child_id, 'variant', product=reference('product', parent_id))
        child.pop('archived')
        bundle = product(kind='bundle', pathName='Бакалея')
        rows = [child, parent, bundle, product(kind='service')]
        folders = [{'id': folder_id, 'pathName': 'НЕ РАБОЧИЕ ТОВАРЫ', 'name': 'Сыры'}]
        with patch.object(source, '_pages', AsyncMock(side_effect=[rows, folders])) as pages, \
                patch.object(source, 'close_moysklad_http_client', AsyncMock()) as close:
            data = {item.item_id: item for item in await source.fetch_classification_catalog()}
        self.assertEqual(len(data), 3)
        self.assertEqual(data[child_id].group_id, folder_id)
        self.assertEqual(data[child_id].group_path, 'НЕ РАБОЧИЕ ТОВАРЫ / Сыры')
        self.assertTrue(data[child_id].archived)
        self.assertFalse(normalize_product(data[child_id])['is_working'])
        self.assertTrue(normalize_product(data[bundle['id']])['is_working'])
        params = pages.await_args_list[0].args[1]
        self.assertNotIn('expand', params)
        self.assertEqual(params['filter'], 'archived=true;archived=false')
        close.assert_awaited_once()

    async def test_missing_folder_parent_or_archive_confirmation_aborts_snapshot(self):
        no_archive = product()
        no_archive.pop('archived')
        cases = [[product(productFolder=reference('productfolder', str(uuid4())))],
                 [product(kind='variant', product=reference('product', str(uuid4())))], [no_archive]]
        for rows in cases:
            with self.subTest(rows=rows), patch.object(source, '_pages', AsyncMock(side_effect=[rows, []])), \
                    patch.object(source, 'close_moysklad_http_client', AsyncMock()) as close:
                with self.assertRaises(ValueError):
                    await source.fetch_classification_catalog()
                close.assert_awaited_once()

    async def test_empty_duplicate_and_unknown_assortment_rows_are_rejected(self):
        row = product()
        for rows in ([], [row, row], [product(kind='unknown')]):
            with self.subTest(rows=rows), patch.object(source, '_pages', AsyncMock(return_value=rows)), \
                    patch.object(source, 'close_moysklad_http_client', AsyncMock()):
                with self.assertRaises(ValueError):
                    await source.fetch_classification_catalog()

    async def test_upstream_timeout_closes_client_and_does_not_return_partial_catalog(self):
        with patch.object(source, '_pages', AsyncMock(side_effect=httpx.ConnectTimeout('unit-only'))), \
                patch.object(source, 'close_moysklad_http_client', AsyncMock()) as close:
            with self.assertRaises(httpx.ConnectTimeout):
                await source.fetch_classification_catalog()
        close.assert_awaited_once()


class ClassificationBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_cli_database_and_schema_checks_precede_moysklad_requests(self):
        import run_product_classification as cli
        from app.db import database
        from app.core import config
        from app.services import product_classification_service as service
        for database_name, schema_ok in [('moyskladopt_bot_db', True), ('moyskladopt_bot_test_db', False)]:
            connection = AsyncMock()
            connection.scalar.return_value = database_name
            connection.run_sync.return_value = {'ok': schema_ok}
            fake_engine = MagicMock(url=make_url('postgresql+asyncpg://unit:dummy@localhost:55432/moyskladopt_bot_test_db'))
            fake_engine.connect.return_value.__aenter__.return_value = connection
            fake_engine.dispose = AsyncMock()
            with self.subTest(database=database_name), patch.object(database, 'engine', fake_engine), \
                    patch.object(database, 'async_session_factory') as factory, \
                    patch.object(config, 'settings', SimpleNamespace(admin_ids=frozenset({7001}))), \
                    patch.object(service, 'is_admin', return_value=True), \
                    patch.object(source, 'fetch_classification_catalog', AsyncMock()) as fetch:
                with self.assertRaises(RuntimeError):
                    await cli.run(cli.parser().parse_args(['sync', '--apply']))
            factory.assert_not_called()
            fetch.assert_not_awaited()
            fake_engine.dispose.assert_awaited_once()

    def test_revision_rejects_production_remote_host_and_wrong_port_before_ddl(self):
        from alembic.script import ScriptDirectory
        from app.db.schema_audit import alembic_config
        revision = ScriptDirectory.from_config(alembic_config()).get_revision('20261204_01').module
        url = make_url('postgresql+asyncpg://unit:dummy@localhost:55432/moyskladopt_bot_test_db')
        for bad in (url.set(database='moyskladopt_bot_db'), url.set(host='remote.example'), url.set(port=5432)):
            connection = MagicMock()
            connection.dialect.name = 'postgresql'
            connection.engine.url = bad
            connection.scalar.return_value = bad.database
            with patch.object(revision.context, 'is_offline_mode', return_value=False), \
                    patch.object(revision.op, 'get_bind', return_value=connection), \
                    patch.object(revision.op, 'execute') as execute, self.assertRaisesRegex(RuntimeError, 'restricted'):
                revision.upgrade()
            execute.assert_not_called()
