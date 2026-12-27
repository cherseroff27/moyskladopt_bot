"""Real PostgreSQL tests. Explicit opt-in via python run_migration_tests.py."""
from datetime import date, datetime, timezone
from decimal import Decimal
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.exc import ProgrammingError

from app.db.base import Base
from app.db.database import engine as application_engine
from app.db.schema_audit import alembic_config, inspect_schema
import app.models as models
from app.services import product_classification_service as classification
from tests.db_safety import assert_test_database, TEST_DB_NAME

OLD_HEAD = "20261102_03"
NEW_HEAD = "20261204_03"
BASELINE_TABLES = frozenset(ScriptDirectory.from_config(alembic_config()).get_revision(
    '20261203_01').module.baseline_metadata().tables)
NOW = datetime(2026, 11, 13, 9, 0, tzinfo=timezone.utc)
ITEM = "00000000-0000-0000-0000-000000000001"
DOCUMENT = "00000000-0000-0000-0000-000000000002"


class BaselineMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert_test_database(application_engine)
        self.admin = create_async_engine(application_engine.url, isolation_level="AUTOCOMMIT")
        self.name = "moyskladopt_migration_" + uuid4().hex
        self.owned_database = False
        self.database = None
        try:
            async with self.admin.connect() as connection:
                self.assertEqual(await connection.scalar(text("SELECT current_database()")), TEST_DB_NAME)
                await connection.execute(text(f'CREATE DATABASE "{self.name}"'))
                self.owned_database = True
            self.database = create_async_engine(application_engine.url.set(database=self.name))
        except BaseException:
            await self.admin.dispose()
            raise

    async def asyncTearDown(self):
        if self.database:
            await self.database.dispose()
        try:
            if self.owned_database:
                async with self.admin.connect() as connection:
                    await connection.execute(text(f'DROP DATABASE "{self.name}"'))
        finally:
            await self.admin.dispose()

    async def migrate(self, revision="head", *, downgrade=False):
        async with self.database.begin() as connection:
            def apply(sync_connection):
                config = alembic_config()
                config.attributes["connection"] = sync_connection
                (command.downgrade if downgrade else command.upgrade)(config, revision)
            await connection.run_sync(apply)

    async def test_global_reset_only_in_disposable_database_preserves_history(self):
        await self.migrate()
        factory = async_sessionmaker(bind=self.database, expire_on_commit=False)
        ids = [str(uuid4()) for _ in range(4)]
        products = [classification.CatalogProduct(ids[0], 'Сыр'),
                    classification.CatalogProduct(ids[1], 'Не рабочий', group_path='НЕ РАБОЧИЕ ТОВАРЫ'),
                    classification.CatalogProduct(ids[2], 'Архив', archived=True),
                    classification.CatalogProduct(ids[3], 'Соус')]
        with patch.object(classification, 'is_admin', return_value=True):
            async with factory() as session, session.begin():
                await classification.import_catalog(session, 7001, products)
                await classification.set_classification(session, 7001, ids[0], status='classified',
                                                        expected_version=0, business_codes=['bakery', 'cafe'], note='старое решение')
                await classification.set_classification(session, 7001, ids[3], status='deferred', expected_version=0)
                await session.execute(models.ProductClassificationState.__table__.update().where(
                    models.ProductClassificationState.item_id == ids[1]).values(status='classified', version=1, updated_by=7001))
                await session.execute(models.ProductBusinessAssignment.__table__.insert().values(
                    item_id=ids[1], business_code='confectionery'))
            async with factory() as session, session.begin():
                self.assertEqual(await classification.reset_preview(session, 7001), {'products': 4, 'changed': 3})
                with self.assertRaises(classification.ClassificationConflict):
                    await classification.reset_all_classifications(session, 7001, expected_changed=2)
                original_execute = session.execute
                async def fail_history_insert(statement, *args, **kwargs):
                    if getattr(getattr(statement, 'table', None), 'name', None) == models.ProductClassificationHistory.__tablename__:
                        raise RuntimeError('simulated history failure')
                    return await original_execute(statement, *args, **kwargs)
                with patch.object(session, 'execute', side_effect=fail_history_insert):
                    with self.assertRaisesRegex(RuntimeError, 'simulated history failure'):
                        await classification.reset_all_classifications(session, 7001, expected_changed=3)
                self.assertEqual((await classification.get_classification(session, 7001, ids[0])).business_codes,
                                 ('bakery', 'cafe'))
                self.assertEqual(await classification.reset_all_classifications(session, 7001, expected_changed=3),
                                 {'products': 4, 'reset': 3})
                self.assertEqual(await classification.reset_all_classifications(session, 7001, expected_changed=0),
                                 {'products': 4, 'reset': 0})
            async with factory() as session:
                for item_id in ids:
                    item = await classification.get_classification(session, 7001, item_id)
                    self.assertEqual((item.status, item.business_codes, item.note), ('new', (), None))
                history = await classification.classification_history(session, 7001, ids[0])
                self.assertEqual(len(history), 2)
                self.assertEqual(history[0]['before']['business_codes'], ['bakery', 'cafe'])
                self.assertEqual(history[0]['after']['action'], 'global_reset')
                self.assertEqual(history[0]['actor_telegram_id'], 7001)
                self.assertEqual(len(await classification.classification_history(session, 7001, ids[1])), 1)

    async def legacy_schema(self, *, with_source=True, with_counterparty=True):
        await self.migrate(OLD_HEAD)
        async with self.database.begin() as connection:
            # Same table.create(checkfirst=True) path as the historical apply_*.py.
            await connection.run_sync(lambda c: Base.metadata.create_all(
                c, tables=[t for t in Base.metadata.sorted_tables if t.name in BASELINE_TABLES]))
            if with_source:
                await connection.execute(text(
                    "ALTER TABLE stock_notifications ADD COLUMN source VARCHAR(12) NOT NULL DEFAULT 'subscription'"
                ))
                await connection.execute(text(
                    "ALTER TABLE stock_notifications ADD CONSTRAINT ck_stock_notification_source "
                    "CHECK (source IN ('subscription', 'personal'))"
                ))
                index = next(i for i in models.StockNotification.__table__.indexes
                             if i.name == "uq_personal_stock_open_client")
                await connection.run_sync(index.create)
            if not with_counterparty:
                await connection.execute(text("ALTER TABLE purchase_history_sync_state DROP COLUMN counterparty_id"))

    async def seed(self):
        async with self.database.begin() as c:
            await c.execute(models.Client.__table__.insert().values(id=1, telegram_id=100001,
                            registration_status="active", organization_name="Fixture"))
            await c.execute(models.StockItem.__table__.insert().values(moysklad_id=ITEM, name="Fixture",
                            stock=12, reserve=2, free_on_hand=10))
            await c.execute(models.StockUnit.__table__.insert().values(moysklad_id=ITEM, unit_name="кг"))
            await c.execute(models.WarehouseStockEvent.__table__.insert().values(id=1, moysklad_id=ITEM,
                            warehouse_code="main", event_type="became_available", quantity_before=0,
                            quantity_after=10, detected_at=NOW))
            await c.execute(models.StockSubscription.__table__.insert().values(client_id=1, moysklad_id=ITEM,
                            warehouse_code="main", created_at=NOW))
            await c.execute(models.StockNotification.__table__.insert().values(event_id=1, client_id=1,
                            source="personal", status="sending", lock_token="fixture-lock", attempts=2,
                            locked_until=NOW))
            await c.execute(models.PersonalStockPreference.__table__.insert().values(client_id=1,
                            interval_hours=72, enabled_since=NOW, last_contact_at=NOW))
            await c.execute(models.PurchaseHistoryLine.__table__.insert().values(client_id=1, source_kind="demand",
                            document_id=DOCUMENT, position_id=ITEM, item_id=ITEM, assortment_type="product",
                            quantity=Decimal("12.345678"), moment_msk=NOW.replace(tzinfo=None)))
            await c.execute(models.PurchaseHistorySyncState.__table__.insert().values(client_id=1,
                            counterparty_id=DOCUMENT, window_start=date(2026, 11, 1),
                            window_end_exclusive=date(2026, 11, 14), demand_count=1, salesreturn_count=0,
                            stored_lines=1, skipped_service_lines=0))
            await c.execute(models.SupplyRequest.__table__.insert().values(id=1, client_id=1, moysklad_id=ITEM,
                            product_name="Fixture", warehouse_code="sample", quantity=Decimal("3.125"),
                            unit="кг", token="a" * 32))
            await c.execute(models.SupplyRequestHistory.__table__.insert().values(request_id=1,
                            actor_telegram_id=100001, to_status="new"))
            await c.execute(models.StockArrivalDocument.__table__.insert().values(kind="supply",
                            document_id=DOCUMENT, number="fixture", moment_msk=NOW.replace(tzinfo=None),
                            warehouse_code="main", active=True, first_seen_at=NOW))
            await c.execute(models.StockArrivalItem.__table__.insert().values(kind="supply", document_id=DOCUMENT,
                            item_kind="product", item_id=ITEM, name="Fixture", quantity=2))
            await c.execute(models.StockArrivalEvent.__table__.insert().values(kind="supply", document_id=DOCUMENT,
                            item_kind="product", item_id=ITEM, event_id=1))
            await c.execute(models.StockArrivalNotificationStart.__table__.insert().values(id=1, started_at=NOW))
            await c.execute(models.StockArrivalRestockWindow.__table__.insert().values(event_id=1, previous_snapshot_at=NOW))

    async def snapshot(self):
        async with self.database.connect() as connection:
            return {name: (await connection.execute(select(table).order_by(*table.primary_key.columns))).all()
                    for name, table in Base.metadata.tables.items() if name in BASELINE_TABLES}

    async def assert_current(self):
        async with self.database.connect() as connection:
            report = await connection.run_sync(inspect_schema)
        self.assertTrue(report["ok"], report["differences"])
        self.assertEqual(report["alembic_current"], [NEW_HEAD])

    async def test_clean_database_matches_all_models_and_keeps_notifications_off(self):
        await self.migrate()
        await self.assert_current()
        async with self.database.connect() as connection:
            self.assertEqual(await connection.scalar(text("SELECT count(*) FROM stock_arrival_notification_start")), 0)
        before = await self.snapshot()
        await self.migrate()
        self.assertEqual(await self.snapshot(), before)

    async def test_legacy_tables_and_all_rows_are_adopted_without_changes(self):
        await self.legacy_schema()
        await self.seed()
        before = await self.snapshot()
        await self.migrate()
        await self.assert_current()
        self.assertEqual(await self.snapshot(), before)
        await self.migrate()
        self.assertEqual(await self.snapshot(), before)

    async def test_missing_historical_columns_are_added(self):
        await self.legacy_schema(with_source=False, with_counterparty=False)
        await self.migrate()
        await self.assert_current()

    async def test_missing_indexes_and_checks_are_repaired(self):
        await self.legacy_schema()
        async with self.database.begin() as c:
            await c.execute(text("DROP INDEX uq_supply_requests_open_catalog"))
            await c.execute(text("ALTER TABLE supply_requests DROP CONSTRAINT ck_supply_requests_quantity"))
        await self.migrate()
        await self.assert_current()

    async def test_incompatible_column_rolls_back_entire_upgrade(self):
        await self.legacy_schema(with_source=False)
        async with self.database.begin() as c:
            await c.execute(text("ALTER TABLE supply_requests ALTER COLUMN quantity TYPE numeric(24,2)"))
        with self.assertRaisesRegex(RuntimeError, "incompatible type"):
            await self.migrate()
        async with self.database.connect() as c:
            self.assertEqual(await c.scalar(text("SELECT version_num FROM alembic_version")), OLD_HEAD)
            columns = await c.run_sync(lambda sync: inspect(sync).get_columns("stock_notifications"))
            self.assertNotIn("source", {col["name"] for col in columns})

    async def test_same_name_with_wrong_check_is_rejected(self):
        await self.legacy_schema()
        async with self.database.begin() as c:
            await c.execute(text("ALTER TABLE supply_requests DROP CONSTRAINT ck_supply_requests_quantity"))
            await c.execute(text("ALTER TABLE supply_requests ADD CONSTRAINT ck_supply_requests_quantity CHECK (quantity >= 0)"))
        with self.assertRaisesRegex(RuntimeError, "incompatible CHECK"):
            await self.migrate()

    async def test_same_name_with_wrong_partial_index_is_rejected(self):
        await self.legacy_schema()
        async with self.database.begin() as c:
            await c.execute(text("DROP INDEX uq_supply_requests_open_catalog"))
            await c.execute(text("CREATE UNIQUE INDEX uq_supply_requests_open_catalog ON supply_requests "
                                 "(client_id, moysklad_id, warehouse_code) WHERE status = 'new'"))
        with self.assertRaisesRegex(RuntimeError, "incompatible predicate"):
            await self.migrate()

    async def test_downgrade_refuses_to_drop_adopted_data(self):
        await self.legacy_schema()
        await self.seed()
        await self.migrate()
        before = await self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "Automatic downgrade is disabled"):
            await self.migrate(OLD_HEAD, downgrade=True)
        self.assertEqual(await self.snapshot(), before)
        await self.assert_current()

    async def test_audit_transaction_is_read_only(self):
        await self.migrate()
        async with self.database.begin() as c:
            await c.execute(text("SET TRANSACTION READ ONLY"))
            report = await c.run_sync(lambda sync: inspect_schema(sync, count_rows=True))
            self.assertEqual(report["read_only"], "on")
            self.assertTrue(report["ok"])
            self.assertTrue(all(t["row_count"] == 0 for name, t in report["tables"].items()
                                if name not in {"alembic_version", "classification_business_types"}))

    async def test_classification_upgrade_preserves_existing_baseline_rows(self):
        await self.migrate('20261203_01')
        await self.seed()
        before = await self.snapshot()
        await self.migrate()
        await self.assert_current()
        self.assertEqual(await self.snapshot(), before)
        async with self.database.connect() as c:
            self.assertEqual(await c.scalar(text('SELECT count(*) FROM classification_business_types')), 14)
            self.assertEqual(await c.scalar(text('SELECT count(*) FROM classification_products')), 0)

    async def test_classification_ddl_failure_rolls_back_all_new_tables(self):
        await self.migrate('20261203_01')
        async with self.database.begin() as c:
            await c.execute(text('CREATE TABLE classification_products (wrong_column integer)'))
        with self.assertRaises(ProgrammingError):
            await self.migrate()
        async with self.database.connect() as c:
            self.assertIsNone(await c.scalar(text("SELECT to_regclass('classification_business_types')")))
            self.assertEqual(await c.scalar(text('SELECT version_num FROM alembic_version')), '20261203_01')

    async def test_classification_downgrade_refuses_existing_catalog_data(self):
        await self.migrate()
        async with self.database.begin() as c:
            await c.execute(models.ClassificationProduct.__table__.insert().values(
                item_id=ITEM, name='Classification fixture', assortment_type='product', archived=False, is_working=True))
        with self.assertRaisesRegex(RuntimeError, 'Classification data exists'):
            await self.migrate('20261203_01', downgrade=True)
        await self.assert_current()

    async def test_empty_classification_schema_can_be_downgraded_and_recreated(self):
        await self.migrate()
        before = await self.snapshot()
        await self.migrate('20261203_01', downgrade=True)
        async with self.database.connect() as c:
            self.assertIsNone(await c.scalar(text("SELECT to_regclass('classification_products')")))
        await self.migrate()
        await self.assert_current()
        self.assertEqual(await self.snapshot(), before)

    async def test_new_business_types_preserve_existing_assignments_and_history(self):
        await self.migrate('20261204_01')
        async with self.database.begin() as c:
            await c.execute(models.ClassificationProduct.__table__.insert().values(
                item_id=ITEM, name='Previously classified', assortment_type='product', archived=False, is_working=True))
            await c.execute(models.ProductClassificationState.__table__.insert().values(
                item_id=ITEM, status='classified', version=1, updated_by=7001))
            await c.execute(models.ProductBusinessAssignment.__table__.insert().values(item_id=ITEM, business_code='bakery'))
            await c.execute(models.ProductClassificationHistory.__table__.insert().values(
                item_id=ITEM, version=1, actor_telegram_id=7001,
                before_data={'status':'new','business_codes':[]},
                after_data={'status':'classified','business_codes':['bakery']}))
        await self.migrate()
        async with self.database.connect() as c:
            self.assertEqual(await c.scalar(text('SELECT count(*) FROM classification_business_types')), 14)
            self.assertEqual(await c.scalar(text('SELECT business_code FROM product_business_assignments')), 'bakery')
            self.assertEqual(await c.scalar(text('SELECT version FROM product_classification_history')), 1)
        async with self.database.begin() as c:
            await c.execute(models.ProductBusinessAssignment.__table__.insert().values(item_id=ITEM, business_code='sushi_asian'))
        with self.assertRaisesRegex(RuntimeError, 'assigned'):
            await self.migrate('20261204_01', downgrade=True)
        await self.assert_current()

    async def test_legacy_confectionery_assignment_is_kept_and_not_selectable(self):
        await self.migrate('20261204_02')
        async with self.database.begin() as c:
            await c.execute(models.ClassificationProduct.__table__.insert().values(
                item_id=ITEM, name='Previously classified', assortment_type='product', archived=False, is_working=True))
            await c.execute(models.ProductClassificationState.__table__.insert().values(
                item_id=ITEM, status='classified', version=1, updated_by=7001))
            await c.execute(models.ProductBusinessAssignment.__table__.insert().values(item_id=ITEM, business_code='confectionery'))
            await c.execute(models.ProductClassificationHistory.__table__.insert().values(
                item_id=ITEM, version=1, actor_telegram_id=7001,
                before_data={'status':'new','business_codes':[]},
                after_data={'status':'classified','business_codes':['confectionery']}))
        await self.migrate()
        async with self.database.connect() as c:
            self.assertEqual(await c.scalar(text("SELECT count(*) FROM classification_business_types WHERE assignable AND code LIKE 'confection%'")), 2)
            self.assertEqual(await c.scalar(text('SELECT business_code FROM product_business_assignments')), 'confectionery')
            self.assertEqual(await c.scalar(text('SELECT version FROM product_classification_history')), 1)
