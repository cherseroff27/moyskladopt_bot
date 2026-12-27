"""Данные подписок: отдельные склады, личный список, страницы и безопасное удаление."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.database import engine
from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_subscription import StockSubscription
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import WarehouseStockItem, WarehouseStockSyncState
from app.services import subscription_list_service as service
from app.services.stock_subscription_service import SubscriptionAccessError, remove_subscription
from tests.db_safety import assert_test_database, database_test


class SubscriptionListDataTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.products = [SimpleNamespace(moysklad_id=str(uuid4()), name=f"Сыр {i}") for i in range(10)]
        self.entries = [(SimpleNamespace(warehouse_code="sample" if i == 1 else "main"),
                         self.products[0 if i < 2 else i - 1]) for i in range(11)]
        self.now = datetime.now(timezone.utc)
        self.stamp = SimpleNamespace(warehouse_code="main", last_completed_at=self.now)
        self.quantities = {(self.products[0].moysklad_id, "main"): Decimal("2.5"),
                           (self.products[0].moysklad_id, "sample"): Decimal(7)}
        self.units = {self.products[0].moysklad_id: "кг"}
        self.session = AsyncMock()
        rows = MagicMock()
        rows.all.return_value = [self.stamp]
        self.session.scalars.return_value = rows
        self.factory = MagicMock()
        self.factory.return_value.__aenter__.return_value = self.session
        self.listing = AsyncMock(side_effect=lambda *args, **kwargs: self.entries)
        self.stocks = AsyncMock(return_value=self.quantities)
        self.labels = AsyncMock(return_value=self.units)
        for name, value in (("async_session_factory", self.factory), ("list_subscriptions", self.listing),
                            ("warehouse_snapshot_ready", AsyncMock(return_value=True)),
                            ("get_warehouse_quantities", self.stocks), ("get_unit_labels", self.labels)):
            p = patch.object(service, name, value)
            p.start()
            self.addCleanup(p.stop)

    async def test_only_visible_rows_are_enriched_and_values_survive_session_close(self):
        result = await service.load_subscription_page(321, page=2)
        ids = [item.moysklad_id for _, item in self.entries[:10]]
        self.listing.assert_awaited_once_with(self.session, 321, page=2)
        self.stocks.assert_awaited_once_with(self.session, ids)
        self.labels.assert_awaited_once_with(self.session, ids)
        self.factory.return_value.__aexit__.assert_awaited_once()
        self.assertEqual(len(result.items), 10)
        self.assertTrue(result.has_next)
        self.products[0].name = "Изменён"
        self.entries[0][0].warehouse_code = "sample"
        self.stamp.last_completed_at = None
        self.quantities.clear()
        self.units.clear()
        self.assertEqual(result.items[0].name, "Сыр 0")
        self.assertEqual(result.items[0].warehouse_code, "main")
        self.assertEqual(result.items[0].quantity, Decimal("2.5"))
        self.assertEqual(result.items[1].quantity, Decimal(7))
        self.assertEqual(result.items[0].unit, "кг")
        self.assertEqual(result.sync_states[0].last_completed_at, self.now)

    async def test_empty_far_page_only_retries_first_page_in_a_new_session(self):
        self.entries = []
        result = await service.load_subscription_page(321, page=200)
        self.assertEqual([c.kwargs["page"] for c in self.listing.await_args_list], [200, 1])
        self.assertEqual(self.factory.return_value.__aexit__.await_count, 2)
        self.assertEqual(result.page, 1)
        self.assertEqual(result.items, ())
        self.assertFalse(result.has_next)


@database_test
class SubscriptionListDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert_test_database(engine)
        self.connection = await engine.connect()
        self.transaction = await self.connection.begin()
        self.factory = async_sessionmaker(bind=self.connection, expire_on_commit=False,
                                          join_transaction_mode="create_savepoint")
        self.patch = patch.object(service, "async_session_factory", self.factory)
        self.patch.start()
        self.telegram_id = 5_000_000_000_000 + uuid4().int % 1_000_000_000_000
        self.other_telegram_id = self.telegram_id + 1
        self.ids = [str(uuid4()) for _ in range(10)]
        self.now = datetime.now(timezone.utc)
        self.expected = [(self.ids[0 if i < 2 else i - 1], "sample" if i == 1 else "main") for i in range(11)]
        async with self.factory() as session:
            client = Client(telegram_id=self.telegram_id, registration_status="active")
            other = Client(telegram_id=self.other_telegram_id, registration_status="active")
            session.add_all([client, other])
            session.add_all([StockItem(moysklad_id=item_id, name=f"Товар {i}", stock=10, reserve=0, free_on_hand=10)
                             for i, item_id in enumerate(self.ids)])
            for code in ("main", "sample"):
                row = await session.get(WarehouseStockSyncState, code)
                if row is None:
                    row = WarehouseStockSyncState(warehouse_code=code)
                    session.add(row)
                row.completed_runs, row.last_item_count, row.last_completed_at = 1, 10, self.now
            await session.flush()
            self.client_id = client.id
            session.add_all([StockSubscription(client_id=client.id, moysklad_id=item_id,
                                               warehouse_code=code, created_at=self.now)
                             for item_id, code in self.expected])
            session.add_all([
                StockSubscription(client_id=other.id, moysklad_id=self.ids[0], warehouse_code="main",
                                  created_at=self.now - timedelta(days=1)),
                StockUnit(moysklad_id=self.ids[0], unit_name="кг"),
                WarehouseStockItem(moysklad_id=self.ids[0], warehouse_code="main", stock=10,
                                   reserve=3, free_on_hand=7, last_seen_at=self.now),
                WarehouseStockItem(moysklad_id=self.ids[0], warehouse_code="sample", stock=Decimal("1.25"),
                                   reserve=0, free_on_hand=Decimal("1.25"), last_seen_at=self.now),
            ])
            await session.commit()

    async def asyncTearDown(self):
        self.patch.stop()
        try:
            await self.transaction.rollback()
        finally:
            await self.connection.close()
            await engine.dispose()

    async def test_personal_list_keeps_order_two_warehouses_and_rechecks_registration(self):
        first = await service.load_subscription_page(self.telegram_id)
        self.assertEqual([(i.item_id, i.warehouse_code) for i in first.items], self.expected[:10])
        self.assertTrue(first.has_next)
        self.assertTrue(first.snapshot_ready)
        self.assertEqual(first.items[0].quantity, Decimal(7))
        self.assertEqual(first.items[1].quantity, Decimal("1.25"))
        self.assertEqual(first.items[0].unit, "кг")
        self.assertIsNone(first.items[2].unit)
        second = await service.load_subscription_page(self.telegram_id, page=2)
        self.assertEqual([(i.item_id, i.warehouse_code) for i in second.items], self.expected[10:])
        self.assertFalse(second.has_next)
        self.assertEqual(second.items[0].quantity, Decimal(0))
        async with self.factory() as session:
            client = await session.get(Client, self.client_id)
            client.registration_status = "rejected"
            await session.commit()
        with self.assertRaises(SubscriptionAccessError):
            await service.load_subscription_page(self.telegram_id)

    async def test_last_row_removal_resets_page_and_other_warehouse_and_client_are_preserved(self):
        async with self.factory() as session, session.begin():
            self.assertTrue(await remove_subscription(session, self.telegram_id, self.ids[-1], warehouse_code="main"))
        result = await service.load_subscription_page(self.telegram_id, page=2)
        self.assertEqual(result.page, 1)
        self.assertEqual(len(result.items), 10)
        self.assertFalse(result.has_next)
        async with self.factory() as session, session.begin():
            self.assertTrue(await remove_subscription(session, self.telegram_id, self.ids[0], warehouse_code="sample"))
        result = await service.load_subscription_page(self.telegram_id)
        pairs = [(i.item_id, i.warehouse_code) for i in result.items]
        self.assertIn((self.ids[0], "main"), pairs)
        self.assertNotIn((self.ids[0], "sample"), pairs)
        other = await service.load_subscription_page(self.other_telegram_id)
        self.assertEqual([(i.item_id, i.warehouse_code) for i in other.items], [(self.ids[0], "main")])
