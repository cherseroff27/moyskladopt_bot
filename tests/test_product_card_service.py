"""Карточка проверяет доступ до фото и освобождает БД перед внешним HTTP."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

from sqlalchemy import delete, select

from app.db.database import async_session_factory, engine
from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_subscription import StockSubscription
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import WarehouseStockItem, WarehouseStockSyncState
from app.services import product_card_service as service
from app.services.stock_subscription_service import SubscriptionAccessError
from tests.db_safety import assert_test_database, database_test

ITEM_ID = str(UUID(int=1201))


class CardServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = AsyncMock()
        self.session.scalar.return_value = SimpleNamespace(name="Сыр", article="A1")
        result = MagicMock()
        result.all.return_value = ["sample"]
        self.session.scalars.return_value = result
        self.factory = MagicMock()
        self.factory.return_value.__aenter__.return_value = self.session
        self.closed = False

        async def close(*args):
            self.closed = True

        self.factory.return_value.__aexit__.side_effect = close
        for name, replacement in (
            ("async_session_factory", self.factory),
            ("require_active_client", AsyncMock(return_value=SimpleNamespace(id=10))),
            ("load_catalog", AsyncMock(return_value=({ITEM_ID: "product"}, {"main": "stamp"}))),
            ("warehouse_snapshot_ready", AsyncMock(return_value=False)),
            ("get_unit_labels", AsyncMock(return_value={ITEM_ID: "кг"})),
            ("get_warehouse_quantities", AsyncMock()),
            ("get_product_image", AsyncMock(return_value=None)),
            ("get_product_prices", AsyncMock(return_value=service.ProductPrices())),
            ("read_image", MagicMock(return_value=None)),
            ("known_empty", MagicMock(return_value=False)),
            ("save_image", MagicMock()),
        ):
            p = patch.object(service, name, replacement)
            p.start()
            self.addCleanup(p.stop)

    async def test_detailed_snapshot_then_image_after_database_close(self):
        async def photo(item_id):
            self.assertTrue(self.closed)
            return "photo"

        async def prices(item_id):
            self.assertTrue(self.closed)
            return service.ProductPrices(Decimal("120"), Decimal("100"), "₽")

        service.get_product_prices.side_effect = prices
        service.get_product_image.side_effect = photo
        card = await service.load_product_card(123, ITEM_ID, detailed_stock=True)
        self.assertIn("REPEATABLE READ READ ONLY", str(self.session.execute.await_args.args[0]))
        service.require_active_client.assert_awaited_once_with(self.session, 123)
        service.load_catalog.assert_awaited_once_with(self.session, item_id=ITEM_ID)
        self.assertEqual(card.name, "Сыр")
        self.assertEqual(card.product, "product")
        self.assertEqual(card.subscribed, frozenset({"sample"}))
        self.assertEqual(card.image, "photo")
        self.assertEqual(card.prices.sale, Decimal("120"))
        self.assertEqual(card.prices.site, Decimal("100"))
        service.get_product_prices.assert_awaited_once_with(ITEM_ID)
        service.get_warehouse_quantities.assert_not_awaited()

    async def test_production_reader_never_falls_back_to_external_image(self):
        reader = service.production_image_reader
        with patch.object(reader, "enabled", return_value=True), \
                patch.object(reader, "telegram_photo", return_value=None) as photo:
            self.assertIsNone(await service._load_card_image(ITEM_ID, True))
            photo.assert_called_once_with(ITEM_ID)
            self.assertIsNone(await service._load_card_image(ITEM_ID, False))
            self.assertEqual(photo.call_count, 1)
        service.get_product_image.assert_not_awaited()
        service.read_image.assert_not_called()
        service.save_image.assert_not_called()

    async def test_production_card_uses_cached_bytes(self):
        reader = service.production_image_reader
        photo = reader.Photo(b"jpeg", "product.jpg", "a" * 64)
        with patch.object(reader, "enabled", return_value=True), \
                patch.object(reader, "telegram_photo", return_value=photo):
            result = await service._load_card_image(ITEM_ID, True)
        self.assertEqual(result.content, photo.content)
        self.assertEqual(result.filename, photo.filename)
        service.get_product_image.assert_not_awaited()

    async def test_deleted_photo_does_not_reload_stale_memory_cache(self):
        service.known_empty.return_value = True
        card = await service.load_product_card(123, ITEM_ID, detailed_stock=True)
        self.assertIsNone(card.image)
        service.get_product_image.assert_not_awaited()

    async def test_no_snapshot_skips_stock_query_and_toggle_skips_photo(self):
        states = MagicMock()
        states.all.return_value = [SimpleNamespace(warehouse_code="main", last_completed_at=None)]
        subs = MagicMock()
        subs.all.return_value = []
        self.session.scalars.side_effect = [states, subs]
        card = await service.load_product_card(123, ITEM_ID, include_image=False)
        self.assertFalse(card.snapshot_ready)
        self.assertEqual(card.quantities, {})
        self.assertEqual(card.unit, "кг")
        service.get_product_prices.assert_awaited_once_with(ITEM_ID)
        service.get_warehouse_quantities.assert_not_awaited()
        service.get_product_image.assert_not_awaited()

    async def test_denied_access_and_missing_product_do_not_load_image(self):
        service.require_active_client.side_effect = SubscriptionAccessError("Закрыт")
        with self.assertRaises(SubscriptionAccessError):
            await service.load_product_card(123, ITEM_ID)
        self.session.scalar.assert_not_awaited()
        service.get_product_image.assert_not_awaited()
        service.get_product_prices.assert_not_awaited()
        service.require_active_client.side_effect = None
        self.session.scalar.return_value = None
        with self.assertRaisesRegex(ValueError, "больше не найден"):
            await service.load_product_card(123, ITEM_ID)
        service.get_product_image.assert_not_awaited()
        service.get_product_prices.assert_not_awaited()

    async def test_bad_id_is_rejected_before_session_or_image(self):
        with self.assertRaises(ValueError):
            await service.load_product_card(123, "bad")
        self.factory.assert_not_called()
        service.get_product_image.assert_not_awaited()
        service.get_product_prices.assert_not_awaited()


@database_test
class CardDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert_test_database(engine)
        price_mock = patch.object(service, "get_product_prices", AsyncMock(return_value=service.ProductPrices()))
        price_mock.start()
        self.addCleanup(price_mock.stop)
        self.item_id = str(uuid4())
        self.telegram_id = 7_000_000_000_000 + uuid4().int % 1_000_000_000_000
        self.now = datetime.now(timezone.utc)
        async with async_session_factory() as session:
            rows = (await session.scalars(select(WarehouseStockSyncState))).all()
            self.old_states = [(s.warehouse_code, s.completed_runs, s.last_completed_at, s.last_item_count)
                               for s in rows]
            for code in ("main", "sample"):
                row = await session.get(WarehouseStockSyncState, code)
                if row is None:
                    row = WarehouseStockSyncState(warehouse_code=code)
                    session.add(row)
                row.completed_runs, row.last_completed_at, row.last_item_count = 1, self.now, 1
            client = Client(telegram_id=self.telegram_id, registration_status="active")
            session.add_all([client, StockItem(moysklad_id=self.item_id, name="Сыр", article="A1",
                                               stock=9, reserve=0, free_on_hand=9)])
            await session.flush()
            self.client_id = client.id
            session.add_all([
                StockUnit(moysklad_id=self.item_id, unit_name="кг"),
                StockSubscription(client_id=client.id, moysklad_id=self.item_id, warehouse_code="sample"),
                WarehouseStockItem(moysklad_id=self.item_id, warehouse_code="main", stock=7, reserve=1,
                                   free_on_hand=6, last_seen_at=self.now),
                WarehouseStockItem(moysklad_id=self.item_id, warehouse_code="sample", stock=2, reserve=0,
                                   free_on_hand=2, last_seen_at=self.now - timedelta(hours=1)),
            ])
            await session.commit()

    async def asyncTearDown(self):
        try:
            async with async_session_factory() as session:
                await session.execute(delete(Client).where(Client.id == self.client_id))
                await session.execute(delete(StockItem).where(StockItem.moysklad_id == self.item_id))
                await session.execute(delete(WarehouseStockSyncState))
                session.add_all([WarehouseStockSyncState(warehouse_code=code, completed_runs=runs,
                                                        last_completed_at=stamp, last_item_count=count)
                                 for code, runs, stamp, count in self.old_states])
                await session.commit()
        finally:
            await engine.dispose()

    async def test_search_reads_real_units_stocks_and_client_subscription(self):
        with patch.object(service, "get_product_image", AsyncMock(return_value=None)):
            card = await service.load_product_card(self.telegram_id, self.item_id)
        self.assertEqual(card.name, "Сыр")
        self.assertEqual(card.article, "A1")
        self.assertEqual(card.unit, "кг")
        self.assertEqual(card.quantities[(self.item_id, "main")], Decimal(6))
        self.assertEqual(card.subscribed, frozenset({"sample"}))
        self.assertTrue(card.snapshot_ready)

    async def test_detailed_card_uses_completed_snapshot_and_rechecks_access(self):
        with patch.object(service, "get_product_image", AsyncMock(return_value=None)) as image:
            card = await service.load_product_card(self.telegram_id, self.item_id, detailed_stock=True)
            self.assertEqual(card.product.stocks, {"main": Decimal(6)})
            self.assertEqual(card.product.unit, "кг")
            self.assertEqual(card.warehouse_snapshots, {"main": self.now, "sample": self.now})
            async with async_session_factory() as session:
                client = await session.get(Client, self.client_id)
                client.registration_status = "rejected"
                await session.commit()
            image.reset_mock()
            with self.assertRaises(SubscriptionAccessError):
                await service.load_product_card(self.telegram_id, self.item_id, detailed_stock=True)
            image.assert_not_awaited()
