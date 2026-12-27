"""Данные страницы поиска: ограниченная выборка, независимые значения и SQL-контракт."""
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
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import WarehouseStockItem, WarehouseStockSyncState
from app.services import catalog_search_service as service
from tests.db_safety import assert_test_database, database_test


class SearchDataTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_visible_products_are_enriched_and_returned_values_are_detached(self):
        raw = [SimpleNamespace(moysklad_id=str(uuid4()), name=f"Сыр {i}") for i in range(6)]
        ids = [row.moysklad_id for row in raw[:5]]
        now = datetime.now(timezone.utc)
        stamp = SimpleNamespace(warehouse_code="main", last_completed_at=now)
        quantities = {(ids[0], "main"): Decimal("2.5")}
        units = {ids[0]: "кг"}
        rows = MagicMock()
        rows.all.return_value = [stamp]
        session = AsyncMock()
        session.scalars.return_value = rows
        factory = MagicMock()
        factory.return_value.__aenter__.return_value = session
        with patch.object(service, "async_session_factory", factory), \
                patch.object(service, "require_active_client", AsyncMock()) as access, \
                patch.object(service, "warehouse_snapshot_ready", AsyncMock(return_value=True)), \
                patch.object(service, "find_items", AsyncMock(return_value=raw)) as find, \
                patch.object(service, "get_warehouse_quantities", AsyncMock(return_value=quantities)) as stocks, \
                patch.object(service, "get_unit_labels", AsyncMock(return_value=units)) as labels:
            result = await service.load_catalog_search(321, "  сыр   моцарелла ", page=2)
        access.assert_awaited_once_with(session, 321)
        find.assert_awaited_once_with(session, "сыр моцарелла", limit=6, offset=5)
        stocks.assert_awaited_once_with(session, ids)
        labels.assert_awaited_once_with(session, ids)
        factory.return_value.__aexit__.assert_awaited_once()
        self.assertEqual(len(result.items), 5)
        self.assertTrue(result.has_next)
        raw[0].name, stamp.last_completed_at = "Изменён", None
        quantities.clear()
        units.clear()
        self.assertEqual(result.items[0].name, "Сыр 0")
        self.assertEqual(result.items[0].unit, "кг")
        self.assertEqual(result.items[0].quantities, {"main": Decimal("2.5"), "sample": Decimal(0)})
        self.assertEqual(result.sync_states[0].last_completed_at, now)


@database_test
class SearchDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert_test_database(engine)
        self.connection = await engine.connect()
        self.transaction = await self.connection.begin()
        self.factory = async_sessionmaker(bind=self.connection, expire_on_commit=False,
                                          join_transaction_mode="create_savepoint")
        self.patch = patch.object(service, "async_session_factory", self.factory)
        self.patch.start()
        self.term = "search" + uuid4().hex[:12]
        self.telegram_id = 6_000_000_000_000 + uuid4().int % 1_000_000_000_000
        self.ids = [str(uuid4()) for _ in range(7)]
        self.now = datetime.now(timezone.utc)
        async with self.factory() as session:
            session.add(Client(telegram_id=self.telegram_id, registration_status="active"))
            for index, item_id in enumerate(self.ids):
                session.add(StockItem(moysklad_id=item_id, name="Артикул ровно" if index == 0 else f"{self.term} product {index}",
                                      article=self.term if index == 0 else None,
                                      stock=10, reserve=0, free_on_hand=10))
            for code in ("main", "sample"):
                row = await session.get(WarehouseStockSyncState, code)
                if row is None:
                    row = WarehouseStockSyncState(warehouse_code=code)
                    session.add(row)
                row.completed_runs, row.last_item_count = 1, 7
                row.last_completed_at = self.now if code == "main" else self.now - timedelta(hours=1)
            await session.flush()
            session.add_all([
                StockUnit(moysklad_id=self.ids[0], unit_name="кг"),
                StockUnit(moysklad_id=self.ids[1], unit_name="шт"),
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

    async def test_real_search_keeps_ranking_pagination_units_and_individual_warehouse_stock(self):
        first = await service.load_catalog_search(self.telegram_id, self.term)
        self.assertTrue(first.snapshot_ready)
        self.assertTrue(first.has_next)
        self.assertEqual([item.item_id for item in first.items], self.ids[:5])
        self.assertEqual(first.items[0].unit, "кг")
        self.assertEqual(first.items[0].quantities, {"main": Decimal(7), "sample": Decimal("1.25")})
        self.assertEqual(first.items[1].unit, "шт")
        self.assertIsNone(first.items[2].unit)
        self.assertEqual({s.warehouse_code: s.last_completed_at for s in first.sync_states},
                         {"main": self.now, "sample": self.now - timedelta(hours=1)})
        second = await service.load_catalog_search(self.telegram_id, self.term, page=2)
        self.assertEqual([item.item_id for item in second.items], self.ids[5:])
        self.assertFalse(second.has_next)
        self.assertEqual(second.items[0].quantities, {"main": Decimal(0), "sample": Decimal(0)})

    async def test_sql_wildcard_characters_in_customer_query_are_matched_literally(self):
        literal_id, other_id = str(uuid4()), str(uuid4())
        async with self.factory() as session:
            session.add_all([
                StockItem(moysklad_id=literal_id, name=f"{self.term}_% сыр", stock=0, reserve=0, free_on_hand=0),
                StockItem(moysklad_id=other_id, name=f"{self.term}XX сыр", stock=0, reserve=0, free_on_hand=0),
            ])
            await session.commit()
        result = await service.load_catalog_search(self.telegram_id, self.term + "_%")
        self.assertEqual([item.item_id for item in result.items], [literal_id])
        self.assertFalse(result.has_next)
