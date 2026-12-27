"""Без сети и БД: безопасные проверки парсинга, событий и транзакционной логики."""
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

from app.integrations.moysklad.stock import (
    StockRow,
    fetch_full_stock,
    parse_stock_row,
)
from app.services.stock_detection import detect_availability_events
from app.services.stock_sync_service import sync_stock_snapshot
from app.models.stock import StockSyncState, StockEvent

ID1 = "acf335a4-20b0-11ee-0a80-13e300011111"
ID2 = "acf335a4-20b0-11ee-0a80-13e300022222"
ID3 = "acf335a4-20b0-11ee-0a80-13e300033333"


def raw(item_id=ID1, stock=3, reserve=0, name="Моцарелла"):
    return {
        "meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/product/{item_id}?expand=supplier"},
        "name": name,
        "article": "A001",
        "stock": stock,
        "reserve": reserve,
        "inTransit": 50,
        "quantity": 53,
    }


def row(item_id=ID1, stock="3", reserve="0", name="Моцарелла"):
    return StockRow(item_id, name, Decimal(stock), Decimal(reserve))


class StockRowTests(unittest.TestCase):
    def test_01_parse_meta_href_even_with_query(self):
        item = parse_stock_row(raw())
        self.assertEqual(item.moysklad_id, ID1)
        self.assertEqual(item.article, "A001")

    def test_02_id_from_assortment_id(self):
        sample = raw()
        sample["assortmentId"] = ID2
        self.assertEqual(parse_stock_row(sample).moysklad_id, ID2)

    def test_03_not_include_expected_stock(self):
        self.assertEqual(parse_stock_row(raw(stock=0)).free_on_hand, 0)

    def test_04_reserved_stock_not_available(self):
        self.assertEqual(parse_stock_row(raw(stock=2, reserve=4)).free_on_hand, 0)

    def test_05_fractional_quantity(self):
        self.assertEqual(parse_stock_row(raw(stock=2.5, reserve=1.1)).free_on_hand, Decimal("1.4"))

    def test_06_invalid_uuid_rejected(self):
        with self.assertRaises(ValueError):
            parse_stock_row(raw(item_id="not-an-id"))

    def test_07_missing_stock_rejected(self):
        sample = raw()
        sample.pop("stock")
        with self.assertRaises(ValueError):
            parse_stock_row(sample)

    def test_08_invalid_reserve_rejected(self):
        with self.assertRaises(ValueError):
            parse_stock_row(raw(reserve="nan"))

    def test_09_empty_name_rejected(self):
        with self.assertRaises(ValueError):
            parse_stock_row(raw(name="  "))


class StockEventsTests(unittest.TestCase):
    def test_10_first_snapshot_no_events(self):
        self.assertEqual(detect_availability_events([row()], {}, has_baseline=False), [])

    def test_11_from_zero_to_positive(self):
        events = detect_availability_events([row()], {ID1: Decimal(0)}, has_baseline=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "became_available")

    def test_12_increase(self):
        events = detect_availability_events([row()], {ID1: Decimal(1)}, has_baseline=True)
        self.assertEqual(events[0].kind, "availability_increased")

    def test_13_decrease_not_alerted(self):
        self.assertEqual(detect_availability_events([row()], {ID1: Decimal(6)}, has_baseline=True), [])

    def test_14_no_extra_event_if_same(self):
        self.assertEqual(detect_availability_events([row()], {ID1: Decimal(3)}, has_baseline=True), [])

    def test_15_missing_items_not_treated_as_zero(self):
        self.assertEqual(detect_availability_events([], {ID1: Decimal(3)}, has_baseline=True), [])

    def test_16_brand_new_item_after_baseline(self):
        events = detect_availability_events([row(ID2)], {ID1: Decimal(5)}, has_baseline=True)
        self.assertEqual(events[0].kind, "became_available")

    def test_17_reserved_stock_does_not_alert(self):
        self.assertEqual(detect_availability_events([row(stock="7", reserve="7")], {}, has_baseline=True), [])


class StockApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_18_pagination_get_only(self):
        http_client = Mock()
        http_client.get = AsyncMock(side_effect=[
            Mock(json=Mock(return_value={"meta": {"size": 2}, "rows": [raw(ID1)]})),
            Mock(json=Mock(return_value={"meta": {"size": 2}, "rows": [raw(ID2)]})),
        ])
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=http_client):
            items = await fetch_full_stock(limit=1)
        self.assertEqual(len(items), 2)
        self.assertEqual(http_client.get.await_count, 2)
        self.assertEqual(http_client.get.await_args_list[0].kwargs["params"]["stockMode"], "all")

    async def test_19_incomplete_response_fails(self):
        client = Mock()
        client.get = AsyncMock(return_value=Mock(json=Mock(return_value={"meta": {"size": 4}, "rows": []})))
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_full_stock()

    async def test_20_duplicate_uuid_fails(self):
        client = Mock()
        client.get = AsyncMock(return_value=Mock(json=Mock(return_value={"meta": {"size": 2}, "rows": [raw(), raw()]})))
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_full_stock()

    async def test_21_unauthorized_report_structure_fails(self):
        client = Mock()
        client.get = AsyncMock(return_value=Mock(json=Mock(return_value={"errors": [{"error": "no rights"}]})))
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_full_stock()

    async def test_22_empty_report_does_not_overwrite(self):
        client = Mock()
        client.get = AsyncMock(return_value=Mock(json=Mock(return_value={"meta": {"size": 0}, "rows": []})))
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_full_stock()

    async def test_23_limited_rows_refused(self):
        client = Mock()
        client.get = AsyncMock(return_value=Mock(json=Mock(return_value={"meta": {"size": 2}, "rows": [raw(ID1), raw(ID2)]})))
        with patch("app.integrations.moysklad.stock.get_moysklad_http_client", return_value=client):
            with self.assertRaises(ValueError):
                await fetch_full_stock(limit=1)


class StockDbServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_24_dry_run_adds_nothing(self):
        session = Mock()
        session.get = AsyncMock(return_value=None)
        session.scalars = AsyncMock(return_value=Mock(all=lambda: []))
        session.execute = AsyncMock()
        session.flush = AsyncMock()
        result = await sync_stock_snapshot(session, [row()], apply=False)
        self.assertTrue(result.first_snapshot)
        self.assertEqual(result.events, [])
        session.add.assert_not_called()
        session.flush.assert_not_awaited()
        session.execute.assert_not_awaited()

    async def test_25_first_snapshot_creates_baseline_without_events(self):
        session = Mock()
        session.get = AsyncMock(return_value=None)
        session.scalars = AsyncMock(return_value=Mock(all=lambda: []))
        session.execute = AsyncMock()
        session.flush = AsyncMock()
        result = await sync_stock_snapshot(session, [row()], apply=True)
        self.assertTrue(result.first_snapshot)
        self.assertEqual(len(result.events), 0)
        self.assertEqual(session.add.call_count, 2)  # item + sync state
        session.execute.assert_awaited_once()

    async def test_26_second_snapshot_creates_event(self):
        state = StockSyncState(id=1, completed_runs=1, last_item_count=1)
        state.last_completed_at = datetime.now(timezone.utc)
        old = Mock(moysklad_id=ID1, free_on_hand=Decimal("0"))
        session = Mock()
        session.get = AsyncMock(return_value=state)
        session.scalars = AsyncMock(return_value=Mock(all=lambda: [old]))
        session.execute = AsyncMock()
        session.flush = AsyncMock()
        result = await sync_stock_snapshot(session, [row()], apply=True)
        self.assertEqual(result.events[0].kind, "became_available")
        self.assertEqual(session.add.call_count, 1)
        self.assertIsInstance(session.add.call_args.args[0], StockEvent)
        self.assertEqual(state.completed_runs, 2)

    async def test_27_duplicate_before_db_write_rejected(self):
        session = Mock()
        session.execute = AsyncMock()
        with self.assertRaises(ValueError):
            await sync_stock_snapshot(session, [row(), row()], apply=True)
        session.execute.assert_not_awaited()

    async def test_28_empty_snapshot_before_db_write_rejected(self):
        session = Mock()
        with self.assertRaises(ValueError):
            await sync_stock_snapshot(session, [], apply=True)
        session.add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
