"""Проверки UUID складов, разбивки по остаткам, базовых событий и подписок.

Без реального API, Telegram и PostgreSQL.
"""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy import UniqueConstraint

from app.integrations.moysklad.stock import StockRow
from app.integrations.moysklad.stock_warehouse import (
    Store, WarehouseQuantity, fetch_pages, fetch_balanced_warehouse_snapshot,
    item_id_from_row, parse_by_store_rows,
    validate_store_mapping,
)
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import WAREHOUSE_CODES
from app.services.stock_subscription_service import validate_warehouse
from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot

P1 = "11111111-1111-4111-8111-111111111111"
P2 = "22222222-2222-4222-8222-222222222222"
S_MAIN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
S_SAMPLE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
S_OTHER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
MAP = {"main": S_MAIN, "sample": S_SAMPLE}
STORES = [
    Store(S_MAIN, "ОСНОВНОЙ склад", False),
    Store(S_SAMPLE, "Образцовый 2 ФЕНИКС", False),
    Store(S_OTHER, "БЕРЕГИНЯ", False),
]


def report_row(product_id=P1, *, stock=10, reserve=2, sample_stock=0, other_stock=777):
    def store(store_id, quantity, reserved=0):
        return {
            "meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/store/{store_id}"},
            "name": "warehouse", "stock": quantity, "reserve": reserved,
        }
    return {
        "meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/product/{product_id}"},
        "stockByStore": [store(S_MAIN, stock, reserve), store(S_SAMPLE, sample_stock), store(S_OTHER, other_stock)],
    }


class StoreRulesTests(unittest.TestCase):
    def test_01_both_stores_required(self):
        self.assertEqual(validate_store_mapping(STORES, MAP), MAP)

    def test_02_names_are_verified(self):
        with self.assertRaisesRegex(ValueError, "не перепутать"):
            validate_store_mapping([Store(S_MAIN, "НЕ ТОТ СКЛАД", False), *STORES[1:]], MAP)

    def test_03_archived_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "архив"):
            validate_store_mapping([STORES[0], Store(S_SAMPLE, "Образцовый 2 ФЕНИКС", True)], MAP)

    def test_04_same_uuid_for_two_places_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_store_mapping(STORES, {"main": S_MAIN, "sample": S_MAIN})

    def test_05_non_selected_store_never_enters_result(self):
        result = parse_by_store_rows([report_row()], MAP, catalog_ids={P1})
        self.assertEqual(len(result), 2)
        self.assertEqual({r.warehouse_code for r in result}, {"main", "sample"})
        self.assertEqual(result[0].free_on_hand, Decimal("8"))
        self.assertEqual(result[1].free_on_hand, Decimal("0"))

    def test_06_wrong_product_id_rejected(self):
        with self.assertRaises(ValueError):
            parse_by_store_rows([report_row()], MAP, catalog_ids={P2})

    def test_07_duplicate_product_rows_rejected(self):
        with self.assertRaisesRegex(ValueError, "дважды"):
            parse_by_store_rows([report_row(), report_row()], MAP, catalog_ids={P1})

    def test_08_missing_reserve_rejected(self):
        row = report_row()
        del row["stockByStore"][0]["reserve"]
        with self.assertRaisesRegex(ValueError, "reserve"):
            parse_by_store_rows([row], MAP, catalog_ids={P1})

    def test_09_bad_store_location_rejected(self):
        with self.assertRaises(ValueError):
            validate_warehouse("other")
        for code in WAREHOUSE_CODES:
            self.assertEqual(validate_warehouse(code), code)

    def test_10_subscription_unique_is_per_warehouse(self):
        uniques = [c for c in StockSubscription.__table__.constraints if isinstance(c, UniqueConstraint)]
        self.assertTrue(any({col.name for col in u.columns} == {"client_id", "moysklad_id", "warehouse_code"} for u in uniques))

    def test_11_missing_warehouse_is_rejected_for_safety(self):
        row = report_row()
        row["stockByStore"] = [p for p in row["stockByStore"] if S_SAMPLE not in p["meta"]["href"]]
        with self.assertRaisesRegex(ValueError, "снимок отклонён"):
            parse_by_store_rows([row], MAP, catalog_ids={P1})

    def test_12_parse_meta_product_id(self):
        self.assertEqual(item_id_from_row(report_row()), P1)


class PaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_12_all_pages_are_loaded(self):
        a = Mock()
        a.json.return_value = {"rows": [{"id": P1}], "meta": {"size": 2}}
        b = Mock()
        b.json.return_value = {"rows": [{"id": P2}], "meta": {"size": 2}}
        client = SimpleNamespace(get=AsyncMock(side_effect=[a, b]))
        with patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client", return_value=client):
            result = await fetch_pages("/test")
        self.assertEqual(len(result), 2)
        self.assertEqual(client.get.await_count, 2)

    async def test_13_missing_second_page_is_rejected(self):
        a = Mock()
        a.json.return_value = {"rows": [{"id": P1}], "meta": {"size": 2}}
        b = Mock()
        b.json.return_value = {"rows": [], "meta": {"size": 2}}
        client = SimpleNamespace(get=AsyncMock(side_effect=[a, b]))
        with patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_pages("/test")


class ZeroTotalReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_opposing_stock_is_added_as_zero_aggregate_without_losing_sample_stock(self):
        source = report_row(P2, stock=-1, reserve=0, sample_stock=1, other_stock=0)
        source["meta"]["type"] = "product"
        response = Mock()
        response.json.return_value = {"id": P2, "archived": False, "name": "Паприка красная", "article": "P-1"}
        client = SimpleNamespace(get=AsyncMock(return_value=response))
        with patch("app.integrations.moysklad.stock_warehouse.fetch_pages", new_callable=AsyncMock, return_value=[source]), \
                patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client", return_value=client):
            catalog, quantities, count = await fetch_balanced_warehouse_snapshot(MAP, [])
        self.assertEqual(count, 1)
        self.assertEqual(catalog, [StockRow(P2, "Паприка красная", Decimal(0), Decimal(0), "P-1")])
        self.assertEqual({row.warehouse_code: row.free_on_hand for row in quantities},
                         {"main": Decimal(0), "sample": Decimal(1)})
        response.raise_for_status.assert_called_once()
        client.get.assert_awaited_once_with(f"/api/remap/1.2/entity/product/{P2}", timeout=20.0)

    async def test_nonzero_total_still_aborts_before_entity_read(self):
        source = report_row(P2, stock=-1, reserve=0, sample_stock=2, other_stock=0)
        source["meta"]["type"] = "product"
        with patch("app.integrations.moysklad.stock_warehouse.fetch_pages", new_callable=AsyncMock, return_value=[source]), \
                patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client") as client:
            with self.assertRaisesRegex(ValueError, "восстановить нулевой общий остаток нельзя"):
                await fetch_balanced_warehouse_snapshot(MAP, [])
        client.assert_not_called()

    async def test_archived_item_and_unknown_type_are_not_reconciled(self):
        source = report_row(P2, stock=-1, reserve=0, sample_stock=1, other_stock=0)
        source["meta"]["type"] = "product"
        response = Mock()
        response.json.return_value = {"id": P2, "archived": True, "name": "Паприка"}
        with patch("app.integrations.moysklad.stock_warehouse.fetch_pages", new_callable=AsyncMock, return_value=[source]), \
                patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client", return_value=SimpleNamespace(get=AsyncMock(return_value=response))):
            with self.assertRaisesRegex(ValueError, "архивирована"):
                await fetch_balanced_warehouse_snapshot(MAP, [])
        source["meta"]["type"] = "consignment"
        with patch("app.integrations.moysklad.stock_warehouse.fetch_pages", new_callable=AsyncMock, return_value=[source]), \
                patch("app.integrations.moysklad.stock_warehouse.get_moysklad_http_client") as client:
            with self.assertRaisesRegex(ValueError, "Несовпадающий тип"):
                await fetch_balanced_warehouse_snapshot(MAP, [])
        client.assert_not_called()


class SyncTests(unittest.IsolatedAsyncioTestCase):
    def session(self, states=None, previous=None):
        class Result:
            def __init__(self, rows):
                self.rows = rows
            def all(self):
                return self.rows
        session = SimpleNamespace(
            execute=AsyncMock(),
            scalars=AsyncMock(side_effect=[Result(previous or []), Result(states or [])]),
            add=Mock(),
            flush=AsyncMock(),
        )
        return session

    def products(self):
        return [StockRow(P1, "Товар 1", Decimal(10), Decimal(0)), StockRow(P2, "Товар 2", Decimal(3), Decimal(0))]

    async def test_14_first_snapshot_no_event(self):
        sess = self.session()
        rows = [WarehouseQuantity(P1, "main", Decimal(10), Decimal(2))]
        summary = await sync_warehouse_snapshot(sess, self.products(), rows, apply=False)
        self.assertEqual(set(summary.first_warehouses), {"main", "sample"})
        self.assertEqual(summary.events, [])
        sess.add.assert_not_called()

    async def test_15_first_apply_creates_four_rows(self):
        sess = self.session()
        rows = [WarehouseQuantity(P1, "main", Decimal(10), Decimal(2))]
        summary = await sync_warehouse_snapshot(sess, self.products(), rows, apply=True)
        self.assertEqual(summary.events, [])
        # 2 товара х 2 склада + 2 записи состояния синхронизации.
        self.assertEqual(sess.add.call_count, 6)
        sess.flush.assert_awaited_once()

    async def test_16_second_snapshot_became_available_only_on_main(self):
        states = [SimpleNamespace(warehouse_code=code, completed_runs=1,
                                  last_completed_at=datetime.now(timezone.utc)) for code in WAREHOUSE_CODES]
        previous = [SimpleNamespace(moysklad_id=P1, warehouse_code="sample", free_on_hand=Decimal(8))]
        sess = self.session(states, previous)
        current = [
            WarehouseQuantity(P1, "main", Decimal(5), Decimal(0)),
            WarehouseQuantity(P1, "sample", Decimal(8), Decimal(0)),
        ]
        summary = await sync_warehouse_snapshot(sess, self.products(), current, apply=False)
        self.assertEqual(len(summary.events), 1)
        self.assertEqual(summary.events[0].warehouse_code, "main")
        self.assertEqual(summary.events[0].kind, "became_available")

    async def test_17_increase_is_warehouse_specific(self):
        states = [SimpleNamespace(warehouse_code=code, completed_runs=2,
                                  last_completed_at=datetime.now(timezone.utc)) for code in WAREHOUSE_CODES]
        previous = [SimpleNamespace(moysklad_id=P1, warehouse_code="sample", free_on_hand=Decimal(2))]
        sess = self.session(states, previous)
        summary = await sync_warehouse_snapshot(sess, self.products(), [WarehouseQuantity(P1, "sample", Decimal(4), Decimal(0))], apply=False)
        self.assertEqual(len(summary.events), 1)
        self.assertEqual(summary.events[0].warehouse_code, "sample")
        self.assertEqual(summary.events[0].kind, "availability_increased")

    async def test_old_warehouse_baseline_does_not_create_arrival_events(self):
        states = [SimpleNamespace(warehouse_code=code, completed_runs=2,
                                  last_completed_at=datetime.now(timezone.utc) - timedelta(days=22))
                  for code in WAREHOUSE_CODES]
        sess = self.session(states, [])
        summary = await sync_warehouse_snapshot(
            sess, self.products(), [WarehouseQuantity(P1, "main", Decimal(5), Decimal(0))], apply=False,
        )
        self.assertEqual(set(summary.events_rebased_warehouses), set(WAREHOUSE_CODES))
        self.assertEqual(summary.events, [])

    async def test_18_invalid_catalog_rejected_before_db(self):
        sess = self.session()
        with self.assertRaises(ValueError):
            await sync_warehouse_snapshot(sess, [], [], apply=True)
        sess.execute.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
