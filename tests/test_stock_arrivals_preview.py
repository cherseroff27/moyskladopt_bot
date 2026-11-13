import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import UUID

from app.integrations.moysklad.stock_arrivals import fetch_stock_arrivals

MAIN, SAMPLE, OTHER, ITEM = (str(UUID(int=i)) for i in range(1, 5))
START, END = datetime(2026, 11, 10), datetime(2026, 11, 14)


def ref(kind, uid):
    return {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{uid}"}}


def document(kind, id_, *, source=MAIN, target=MAIN, applicable=True, **extra):
    row = {"id": str(UUID(int=id_)), "name": str(id_), "moment": "2026-11-12 05:46:00",
           "applicable": applicable, **extra}
    if kind == "supply":
        row["store"] = ref("store", target)
    else:
        row.update(sourceStore=ref("store", source), targetStore=ref("store", target))
    return row


def position(id_, quantity, kind="product"):
    return {"id": str(UUID(int=id_)), "assortment": {**ref(kind, ITEM), "name": "Салями"}, "quantity": quantity}


class StockArrivalPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_confirmed_routes_fetch_positions(self):
        supply = document("supply", 10)
        move = document("move", 20, target=SAMPLE)

        async def pages(path, params, **kwargs):
            if path.endswith("/supply"):
                return [supply, document("supply", 11, target=SAMPLE), document("supply", 12, applicable=False),
                        document("supply", 13, deleted="2026-11-12 08:00:00")]
            if path.endswith("/move"):
                return [move, document("move", 21, source=SAMPLE), document("move", 22, source=OTHER, target=SAMPLE)]
            self.assertIn(path.split("/")[-2], {supply["id"], move["id"]})
            return [position(100, "2.5"), position(101, 1), position(102, 1, "service")]

        with patch("app.integrations.moysklad.stock_arrivals._pages", AsyncMock(side_effect=pages)) as mock:
            arrivals = await fetch_stock_arrivals(MAIN, SAMPLE, START, END)
        self.assertEqual(mock.await_count, 4)
        self.assertEqual({(doc.kind, doc.warehouse_code) for doc in arrivals}, {("supply", "main"), ("move", "sample")})
        for doc in arrivals:
            self.assertEqual(doc.items[0].quantity, Decimal("3.5"))
            self.assertEqual(len(doc.items), 1)
            self.assertEqual(doc.skipped_services, 1)

    async def test_duplicate_position_is_rejected(self):
        replies = [[document("supply", 10)], [position(100, 1), position(100, 1)]]
        with patch("app.integrations.moysklad.stock_arrivals._pages", AsyncMock(side_effect=replies)):
            with self.assertRaisesRegex(ValueError, "позицию документа дважды"):
                await fetch_stock_arrivals(MAIN, SAMPLE, START, END)

    async def test_duplicate_document_is_rejected(self):
        row = document("supply", 10)
        with patch("app.integrations.moysklad.stock_arrivals._pages", AsyncMock(side_effect=[[row, row], []])):
            with self.assertRaisesRegex(ValueError, "документ supply дважды"):
                await fetch_stock_arrivals(MAIN, SAMPLE, START, END)

    async def test_consignment_keeps_its_own_identity_for_verification(self):
        replies = [[document("supply", 10)], [position(100, "2.5", "consignment")], []]
        with patch("app.integrations.moysklad.stock_arrivals._pages", AsyncMock(side_effect=replies)):
            arrivals = await fetch_stock_arrivals(MAIN, SAMPLE, START, END)
        self.assertEqual(arrivals[0].items[0].kind, "consignment")


class StockArrivalPaginationTests(unittest.IsolatedAsyncioTestCase):
    async def test_changing_document_count_interrupts_scan(self):
        from app.integrations.moysklad.purchase_history import _pages

        first_page = {"meta": {"size": 2}, "rows": [{"id": "a"}]}
        changed_page = {"meta": {"size": 1}, "rows": []}
        with patch("app.integrations.moysklad.purchase_history._get_json",
                   AsyncMock(side_effect=[first_page, changed_page])):
            with self.assertRaisesRegex(ValueError, "изменился между страницами"):
                await _pages("/entity/supply", {}, max_rows=10, page_size=1)
