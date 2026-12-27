"""C1: валидация, полный импорт, история, атомарность и конкурирующие сотрудники."""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.business_types import BUSINESS_TYPES
from app.db.database import engine, async_session_factory
from app.models.product_classification import (
    ClassificationProduct as Product, ProductClassificationState as State,
    ProductBusinessAssignment as Assignment, ProductClassificationHistory as History,
)
from app.models.stock import StockItem
from app.models.client import Client
from app.services.manual_business_selection import business_code, load_manual_business_profile
from app.services import product_classification_service as s
from tests.db_safety import assert_test_database, database_test


class ClassificationRulesTests(unittest.TestCase):
    def test_registration_labels_resolve_to_manual_codes(self):
        self.assertEqual(business_code('Кондитеры-любители'), 'confectioners')
        self.assertEqual(business_code('Кондитерская'), 'confectionery_production')
        self.assertEqual(business_code('Фаст-фуд'), 'fastfood')
        self.assertIsNone(business_code('несуществующий вид бизнеса'))

    def test_registration_reference_is_shared_and_other_is_not_a_specialization(self):
        from app.handlers.registration import BUSINESS_TYPES as registration_types
        self.assertIs(registration_types, BUSINESS_TYPES)
        self.assertEqual(len(BUSINESS_TYPES), 13)
        self.assertEqual({'confectioners', 'confectionery_production'},
                         {code for code in BUSINESS_TYPES if 'confection' in code})
        with self.assertRaises(ValueError):
            s.classification_change('classified', ['confectionery'], 0, None)
        self.assertNotIn('other', s.ASSIGNABLE_BUSINESS_TYPES)

    def test_normalization_and_nonworking_group_use_exact_path_components(self):
        item = s.CatalogProduct(str(uuid4()).upper(), '  Сыр   мягкий ', group_path=' Еда / НЕ РАБОЧИЕ ТОВАРЫ / Сыры ')
        row = s.normalize_product(item)
        self.assertEqual(row['name'], 'Сыр мягкий')
        self.assertFalse(row['is_working'])
        self.assertEqual(row['item_id'], item.item_id.lower())
        self.assertTrue(s.normalize_product(replace(item, group_path='Не рабочие товары новые'))['is_working'])

    def test_invalid_metadata_is_not_accepted(self):
        valid = s.CatalogProduct(str(uuid4()), 'Сыр')
        for item in (replace(valid, item_id='bad'), replace(valid, name=''), replace(valid, name='x'*513),
                     replace(valid, group_id='bad'), replace(valid, archived='false'), replace(valid, assortment_type='service')):
            with self.subTest(item=item), self.assertRaises(ValueError):
                s.normalize_product(item)

    def test_statuses_assignments_and_expected_version_are_validated(self):
        self.assertEqual(s.classification_change('classified', ['restaurant', 'cafe', 'cafe'], 0, '  note  '),
                         (('cafe', 'restaurant'), 'note'))
        for status, codes, version in [('bad', [], 0), ('classified', [], 0), ('none', ['cafe'], 0),
                                        ('deferred', ['cafe'], 0), ('new', ['cafe'], 0),
                                        ('classified', ['other'], 0), ('classified', ['unknown'], 0),
                                        ('none', [], True), ('none', [], -1), ('none', 'cafe', 0), ('none', None, 0)]:
            with self.subTest(status=status, codes=codes, version=version), self.assertRaises(ValueError):
                s.classification_change(status, codes, version, None)

    def test_actor_is_validated_before_admin_lookup(self):
        with patch.object(s, 'is_admin', return_value=True) as lookup:
            for value in (True, 0, -1, '1', 2**63):
                with self.subTest(value=value), self.assertRaises(s.ClassificationAccessError):
                    s.require_classification_admin(value)
            lookup.assert_not_called()

    def test_only_bot_admin_can_reset_every_product(self):
        from types import SimpleNamespace
        with patch.object(s, 'settings', SimpleNamespace(classification_staff=frozenset({7002}))), \
                patch.object(s, 'is_admin', return_value=False):
            s.require_classification_admin(7002)
            with self.assertRaises(s.ClassificationAccessError):
                s.require_global_reset_admin(7002)

    def test_cli_writes_need_apply_and_classification_needs_version(self):
        import run_product_classification as cli
        args = cli.parser().parse_args(['set', str(uuid4()), '--status', 'classified', '--business', 'cafe', '--version', '0'])
        self.assertFalse(args.apply)
        self.assertEqual(args.business, ['cafe'])
        self.assertFalse(cli.parser().parse_args(['sync']).apply)


class ClassificationAccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_public_operations_deny_access_before_database_or_input_iteration(self):
        session = AsyncMock()
        with patch.object(s, 'is_admin', return_value=False):
            operations = [s.get_classification(session, 100, str(uuid4())), s.list_classifications(session, 100),
                          s.list_business_types(session, 100), s.classification_history(session, 100, str(uuid4())),
                          s.import_catalog(session, 100, None),
                          s.set_classification(session, 100, str(uuid4()), status='none', expected_version=0)]
            for operation in operations:
                with self.assertRaises(s.ClassificationAccessError):
                    await operation
        session.execute.assert_not_awaited()
        session.scalar.assert_not_awaited()
        session.scalars.assert_not_awaited()


@database_test
class ClassificationDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert_test_database(engine)
        self.connection = await engine.connect()
        self.transaction = await self.connection.begin()
        self.factory = async_sessionmaker(bind=self.connection, expire_on_commit=False, join_transaction_mode='create_savepoint')
        self.admin_patch = patch.object(s, 'is_admin', return_value=True)
        self.admin_patch.start()
        self.actor = 7001
        self.ids = [str(uuid4()) for _ in range(4)]
        self.products = [s.CatalogProduct(self.ids[0], 'Сыр', article='A_10%', group_path='Еда / Сыры'),
                         s.CatalogProduct(self.ids[1], 'Скрытый', group_path='НЕ РАБОЧИЕ ТОВАРЫ / Сыры'),
                         s.CatalogProduct(self.ids[2], 'Архив', archived=True), s.CatalogProduct(self.ids[3], 'Соус')]
        await self.import_rows(self.products)

    async def asyncTearDown(self):
        self.admin_patch.stop()
        try:
            await self.transaction.rollback()
        finally:
            await self.connection.close()
            await engine.dispose()

    async def import_rows(self, rows):
        async with self.factory() as session, session.begin():
            return await s.import_catalog(session, self.actor, rows)

    async def test_client_selection_uses_only_manual_assignments_and_rechecks_after_edit(self):
        async with self.factory() as session, session.begin():
            client = Client(telegram_id=89123456701, business_type='Кафе', registration_status='active')
            session.add(client)
            session.add_all([StockItem(moysklad_id=item_id, name=name, stock=0, reserve=0, free_on_hand=0)
                             for item_id, name in ((self.ids[0], 'Сыр'), (self.ids[1], 'Скрытый'),
                                                   (self.ids[2], 'Архив'), (self.ids[3], 'Соус'))])
            await session.flush()
            client_id = client.id
            await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0,
                                       business_codes=['cafe'])
        async with self.factory() as session:
            first = await load_manual_business_profile(session, client_id)
            self.assertEqual([entry.product.item_id for entry in first.recommendations], [self.ids[0]])
            self.assertEqual(first.recommendations[0].source, 'business')
            self.assertFalse((await load_manual_business_profile(session, client_id, candidate_ids={self.ids[3]})).recommendations)
            self.assertFalse((await load_manual_business_profile(session, client_id, candidate_ids=set())).recommendations)
        async with self.factory() as session, session.begin():
            await s.set_classification(session, self.actor, self.ids[0], status='none', expected_version=1)
            await s.set_classification(session, self.actor, self.ids[3], status='classified', expected_version=0,
                                       business_codes=['restaurant'])
        async with self.factory() as session:
            self.assertFalse((await load_manual_business_profile(session, client_id,
                              selected_ids=(self.ids[0], self.ids[3]))).recommendations)

    async def test_random_sample_changes_on_new_open_and_keeps_saved_page_order(self):
        async with self.factory() as session, session.begin():
            client = Client(telegram_id=89123456702, business_type='Ресторан', registration_status='active')
            session.add(client)
            session.add_all(StockItem(moysklad_id=item_id, name=f'Товар {i}', stock=0, reserve=0, free_on_hand=0)
                            for i, item_id in enumerate((self.ids[0], self.ids[3])))
            await session.flush()
            client_id = client.id
            for item_id in (self.ids[0], self.ids[3]):
                await s.set_classification(session, self.actor, item_id, status='classified', expected_version=0,
                                           business_codes=['restaurant'])
        with patch('app.services.manual_business_selection._RANDOM') as rng:
            rng.shuffle.side_effect = lambda items: items.sort(reverse=rng.shuffle.call_count % 2 == 0)
            async with self.factory() as session:
                first = await load_manual_business_profile(session, client_id, limit=1)
                second = await load_manual_business_profile(session, client_id, limit=1)
                saved = await load_manual_business_profile(session, client_id, selected_ids=(self.ids[0],), limit=1)
            self.assertEqual(rng.shuffle.call_count, 2)
            self.assertEqual(saved.recommendations[0].product.item_id, self.ids[0])
            self.assertNotEqual(first.recommendations[0].product.item_id, second.recommendations[0].product.item_id)

    async def test_batch_additive_preserves_history_and_noop_version(self):
        a,b=self.ids[0],self.ids[3]
        async with self.factory() as session, session.begin():
            await s.set_classification(session,self.actor,a,status='classified',expected_version=0,
                                       business_codes=['cafe'],note='исходная заметка')
            result=await s.batch_classify(session,self.actor,items=[{'item_id':b,'version':0},{'item_id':a,'version':1}],
                                          action='add',business_codes=['bakery'])
            self.assertEqual(result,{'selected':2,'changed':2,'unchanged':0})
            first=await s.get_classification(session,self.actor,a)
            second=await s.get_classification(session,self.actor,b)
            self.assertEqual(first.business_codes,('bakery','cafe'))
            self.assertEqual(first.note,'исходная заметка')
            self.assertEqual(second.business_codes,('bakery',))
            self.assertEqual(len(await s.classification_history(session,self.actor,a)),2)
            result=await s.batch_classify(session,self.actor,items=[{'item_id':a,'version':2},{'item_id':b,'version':1}],
                                          action='add',business_codes=['bakery'])
            self.assertEqual(result,{'selected':2,'changed':0,'unchanged':2})
            with self.assertRaises(ValueError):
                await s.batch_classify(session,self.actor,items=[{'item_id':a,'version':2},{'item_id':b,'version':1}],
                                       action='none',business_codes=[])
            self.assertEqual((await s.get_classification(session,self.actor,a)).version,2)

    async def test_batch_rejects_stale_and_rolls_back_first_write_on_failure(self):
        a,b=sorted([self.ids[0],self.ids[3]])
        items=[{'item_id':a,'version':0},{'item_id':b,'version':0}]
        async with self.factory() as session, session.begin():
            with self.assertRaises(s.ClassificationConflict):
                await s.batch_classify(session,self.actor,items=[items[0],dict(items[1],version=1)],
                                       action='add',business_codes=['cafe'])
            original=s.set_classification
            async def fail_second(*args,**kwargs):
                if args[2]==b:
                    raise RuntimeError('test rollback')
                return await original(*args,**kwargs)
            with patch.object(s,'set_classification',side_effect=fail_second):
                with self.assertRaises(RuntimeError):
                    await s.batch_classify(session,self.actor,items=items,action='add',business_codes=['cafe'])
            for item_id in (a,b):
                self.assertEqual((await s.get_classification(session,self.actor,item_id)).version,0)
                self.assertFalse(await s.classification_history(session,self.actor,item_id))
            result=await s.batch_classify(session,self.actor,items=items,action='deferred',business_codes=[])
            self.assertEqual(result['changed'],2)

    async def test_queue_metadata_defaults_and_catalog_independence_from_stock(self):
        async with self.factory() as session:
            rows = await s.list_classifications(session, self.actor)
            self.assertEqual({row.item_id for row in rows}, {self.ids[0], self.ids[3]})
            self.assertTrue(all(row.version == 0 and row.status == 'new' and not row.business_codes for row in rows))
            self.assertIsNone(await session.get(StockItem, self.ids[0]))
            result = await s.list_classifications(session, self.actor, query='A_10%')
            self.assertEqual([row.item_id for row in result], [self.ids[0]])
            businesses = await s.list_business_types(session, self.actor)
            self.assertEqual({row['code']: row['name'] for row in businesses if row['assignable']},
                             {key: value for key, value in BUSINESS_TYPES.items() if key != 'other'})
            self.assertFalse(next(row['assignable'] for row in businesses if row['code'] == 'other'))
            self.assertFalse(next(row['assignable'] for row in businesses if row['code'] == 'confectionery'))

    async def test_search_within_selected_status_for_reclassification(self):
        async with self.factory() as session, session.begin():
            await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0,
                                       business_codes=['confectionery_production'])
        async with self.factory() as session:
            for term in ('Сыр', 'A_10%'):
                result = await s.list_classifications(session, self.actor, status='classified', query=term)
                self.assertEqual([(item.item_id, item.status) for item in result], [(self.ids[0], 'classified')])
            self.assertFalse(await s.list_classifications(session, self.actor, status='new', query='Сыр'))

    async def test_old_confectionery_assignment_opens_under_professional_basket(self):
        async with self.factory() as session, session.begin():
            await session.execute(update(State).where(State.item_id == self.ids[0]).values(
                status='classified', version=1, updated_by=self.actor))
            await session.execute(insert(Assignment).values(item_id=self.ids[0], business_code='confectionery'))
            card = await s.get_classification(session, self.actor, self.ids[0])
            self.assertEqual(card.business_codes, ('confectionery_production',))
            revised = await s.set_classification(session, self.actor, self.ids[0], status='classified',
                                                  expected_version=1,
                                                  business_codes=['confectionery_production', 'bakery'], note='уточнено')
            self.assertEqual(revised.business_codes, ('bakery', 'confectionery_production'))
            self.assertEqual((await s.classification_history(session, self.actor, self.ids[0]))[0]['before']['business_codes'],
                             ['confectionery_production'])

    async def test_multiple_assignments_edit_history_noop_and_stale_version(self):
        async with self.factory() as session, session.begin():
            first = await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0,
                                               business_codes=['restaurant', 'cafe'], note=' первая ')
            self.assertEqual(first.business_codes, ('cafe', 'restaurant'))
            second = await s.set_classification(session, 7002, self.ids[0], status='classified', expected_version=1,
                                                business_codes=['bakery'])
            self.assertEqual(second.version, 2)
            same = await s.set_classification(session, 7002, self.ids[0], status='classified', expected_version=2,
                                              business_codes=['bakery'])
            self.assertEqual(same.version, 2)
            with self.assertRaises(s.ClassificationConflict):
                await s.set_classification(session, self.actor, self.ids[0], status='none', expected_version=1)
            history = await s.classification_history(session, self.actor, self.ids[0])
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]['actor_telegram_id'], 7002)
            self.assertEqual(history[0]['before']['business_codes'], ['cafe', 'restaurant'])
            self.assertEqual(history[0]['after']['business_codes'], ['bakery'])
            self.assertEqual(history[1]['before']['version'], 0)
            history[0]['after']['business_codes'].append('corrupted-reader-copy')
            self.assertEqual((await s.classification_history(session, self.actor, self.ids[0]))[0]['after']['business_codes'], ['bakery'])
            self.assertEqual((await s.get_classification(session, self.actor, self.ids[0])).business_codes, ('bakery',))

    async def test_none_deferred_and_reset_new_are_different_states(self):
        async with self.factory() as session, session.begin():
            for version, status in enumerate(['deferred', 'none', 'classified', 'new']):
                value = await s.set_classification(session, self.actor, self.ids[0], status=status, expected_version=version,
                                                   business_codes=['cafe'] if status == 'classified' else [])
                self.assertEqual((value.status, value.version), (status, version + 1))
            self.assertEqual(len(await s.classification_history(session, self.actor, self.ids[0])), 4)

    async def test_catalog_refresh_preserves_classification_and_hides_missing_or_nonworking_products(self):
        async with self.factory() as session, session.begin():
            await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0,
                                       business_codes=['cafe'])
        renamed = replace(self.products[0], name='Новое название', group_path='НЕ РАБОЧИЕ ТОВАРЫ')
        await self.import_rows([renamed, self.products[3]])
        async with self.factory() as session:
            item = await s.get_classification(session, self.actor, self.ids[0])
            self.assertEqual((item.name, item.version, item.business_codes), ('Новое название', 1, ('cafe',)))
            self.assertFalse((await s.get_classification(session, self.actor, self.ids[1])).in_catalog)
            self.assertEqual({r.item_id for r in await s.list_classifications(session, self.actor, status=None)}, {self.ids[3]})
            with self.assertRaisesRegex(ValueError, 'исключён'):
                await s.set_classification(session, self.actor, self.ids[0], status='none', expected_version=1)
        await self.import_rows([replace(renamed, group_path='Сыры'), self.products[3]])
        async with self.factory() as session:
            self.assertEqual(len(await s.classification_history(session, self.actor, self.ids[0])), 1)
            self.assertNotIn(self.ids[0], {r.item_id for r in await s.list_classifications(session, self.actor)})

    async def test_invalid_full_snapshots_leave_current_catalog_intact(self):
        for rows in ([], [self.products[0], self.products[0]], [replace(self.products[0], name='')]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                await self.import_rows(rows)
        async with self.factory() as session:
            self.assertTrue((await s.get_classification(session, self.actor, self.ids[0])).in_catalog)

    async def test_database_constraints_protect_assignments_versions_and_history(self):
        async with self.factory() as session, session.begin():
            await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0, business_codes=['cafe'])
            statements = [insert(Assignment).values(item_id=self.ids[0], business_code='cafe'),
                          insert(Assignment).values(item_id=self.ids[0], business_code='unknown'),
                          update(State).where(State.item_id == self.ids[0]).values(status='bad'),
                          update(State).where(State.item_id == self.ids[0]).values(updated_by=None)]
            for statement in statements:
                with self.assertRaises(IntegrityError):
                    async with session.begin_nested():
                        await session.execute(statement)
            self.assertEqual((await s.get_classification(session, self.actor, self.ids[0])).version, 1)

    async def test_failure_after_writes_rolls_back_state_assignments_and_audit(self):
        async with self.factory() as session, session.begin():
            flush = session.flush

            async def fail_on_audit(*args, **kwargs):
                if any(isinstance(row, History) for row in session.new):
                    raise RuntimeError('injected audit failure')
                return await flush(*args, **kwargs)

            with patch.object(session, 'flush', side_effect=fail_on_audit), self.assertRaisesRegex(RuntimeError, 'injected'):
                await s.set_classification(session, self.actor, self.ids[0], status='classified', expected_version=0,
                                           business_codes=['cafe'])
            item = await s.get_classification(session, self.actor, self.ids[0])
            self.assertEqual((item.version, item.status, item.business_codes), (0, 'new', ()))
            self.assertEqual(await s.classification_history(session, self.actor, self.ids[0]), ())

    async def test_large_import_is_batched_and_does_not_create_manual_history(self):
        products = [s.CatalogProduct(str(uuid4()), f'Товар {i}') for i in range(501)]
        self.assertEqual(await self.import_rows(products), 501)
        async with self.factory() as session:
            self.assertEqual(await session.scalar(select(func.count()).select_from(Product).where(Product.in_catalog)), 501)
            self.assertEqual(len(await s.list_classifications(session, self.actor, limit=100, offset=500)), 1)
            self.assertEqual(await s.classification_history(session, self.actor, products[0].item_id), ())


@database_test
class ClassificationConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_connections_with_same_version_cannot_overwrite_each_other(self):
        assert_test_database(engine)
        item_id = str(uuid4())
        locked, release, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        with patch.object(s, 'is_admin', return_value=True):
            async with async_session_factory() as session, session.begin():
                session.add(Product(item_id=item_id, name='Concurrent fixture', assortment_type='product', archived=False, is_working=True))
                await session.flush()
                session.add(State(item_id=item_id))
            async def first():
                async with async_session_factory() as session, session.begin():
                    result = await s.set_classification(session, 7001, item_id, status='classified', expected_version=0, business_codes=['cafe'])
                    locked.set()
                    await release.wait()
                    return result
            async def second():
                second_started.set()
                async with async_session_factory() as session, session.begin():
                    return await s.set_classification(session, 7002, item_id, status='classified', expected_version=0, business_codes=['restaurant'])
            tasks = []
            try:
                tasks.append(asyncio.create_task(first()))
                await asyncio.wait_for(locked.wait(), 5)
                tasks.append(asyncio.create_task(second()))
                await second_started.wait()
                await asyncio.sleep(.05)
                self.assertFalse(tasks[1].done())
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
                self.assertEqual(results[0].version, 1)
                self.assertIsInstance(results[1], s.ClassificationConflict)
                async with async_session_factory() as session:
                    self.assertEqual((await s.get_classification(session, 7001, item_id)).business_codes, ('cafe',))
                    self.assertEqual(len(await s.classification_history(session, 7001, item_id)), 1)
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                async with async_session_factory() as session, session.begin():
                    for model in (History, Assignment, State, Product):
                        await session.execute(delete(model).where(model.item_id == item_id))
                await engine.dispose()
