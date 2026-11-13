"""C1.1: локальные регрессионные проверки без доступа к МойСклад/Telegram."""
from __future__ import annotations

import unittest
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy.schema import CreateTable
from sqlalchemy.dialects import postgresql

from app.integrations.moysklad.purchase_history import (
    _pages, fetch_counterparty_documents, reference_identity,
    strict_uuid, RawDocument,
)
from app.models.purchase_history import PurchaseHistoryLine, PurchaseHistorySyncState
from app.services.purchase_history_service import (
    period_bounds, parse_moment, parse_positive_quantity, prepare_history,
)


AGENT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DOC_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RETURN_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
POSITION_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
PRODUCT_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def ref(entity_type, item_id):
    return {"meta": {"href": f"https://api.moysklad.ru/api/remap/1.2/entity/{entity_type}/{item_id}"}}


def doc(*, kind="demand", doc_id=DOC_ID, quantity="5", assorted_type="product", applicable=True):
    return RawDocument(kind, {
        "id": doc_id, "applicable": applicable,
        "agent": ref("counterparty", AGENT_ID),
        "moment": "2026-11-01 10:00:00.000",
    }, [{"id": POSITION_ID, "assortment": ref(assorted_type, PRODUCT_ID), "quantity": quantity}])


START, END = datetime(2026, 9, 1), datetime(2026, 12, 1)


class PurchaseHistoryParsingTests(unittest.TestCase):
    def test_uuid_normalization(self):
        self.assertEqual(strict_uuid(AGENT_ID.upper()), AGENT_ID)

    def test_uuid_rejected(self):
        with self.assertRaises(ValueError):
            strict_uuid("not uuid")

    def test_reference_requires_trusted_host(self):
        with self.assertRaises(ValueError):
            reference_identity({"meta": {"href": f"https://evil.example/entity/product/{PRODUCT_ID}"}}, expected_types=("product",))

    def test_reference_valid(self):
        self.assertEqual(reference_identity(ref("product", PRODUCT_ID), expected_types=("product",)), ("product", PRODUCT_ID))

    def test_reference_rejects_wrong_type(self):
        with self.assertRaises(ValueError):
            reference_identity(ref("employee", PRODUCT_ID), expected_types=("product",))

    def test_month_window(self):
        a, b = period_bounds(90, today=date(2026, 11, 12))
        self.assertEqual((b - a).days, 90)
        self.assertEqual(b, datetime(2026, 11, 13))

    def test_invalid_window(self):
        with self.assertRaises(ValueError):
            period_bounds(366)

    def test_moscow_moment(self):
        self.assertEqual(parse_moment("2026-11-01 10:00:00.000"), datetime(2026, 11, 1, 10))

    def test_quantity_decimal(self):
        self.assertEqual(parse_positive_quantity("2.500"), Decimal("2.500"))

    def test_quantity_nan_negative_bool_precision(self):
        for q in ("NaN", "Infinity", -1, 0, True, "0.0000001"):
            with self.subTest(q=q), self.assertRaises(ValueError):
                parse_positive_quantity(q)

    def test_demand_is_positive(self):
        got = prepare_history([doc()], AGENT_ID, START, END)
        self.assertEqual(got.demand_count, 1)
        self.assertEqual(got.lines[0].quantity, Decimal("5"))

    def test_returns_negative(self):
        got = prepare_history([doc(kind="salesreturn", doc_id=RETURN_ID)], AGENT_ID, START, END)
        self.assertEqual(got.salesreturn_count, 1)
        self.assertEqual(got.lines[0].quantity, Decimal("-5"))

    def test_service_excluded(self):
        got = prepare_history([doc(assorted_type="service")], AGENT_ID, START, END)
        self.assertEqual((len(got.lines), got.skipped_service), (0, 1))

    def test_variant_supported(self):
        got = prepare_history([doc(assorted_type="variant")], AGENT_ID, START, END)
        self.assertEqual(got.lines[0].assortment_type, "variant")

    def test_inactive_document_rejected(self):
        with self.assertRaises(ValueError):
            prepare_history([doc(applicable=False)], AGENT_ID, START, END)

    def test_another_agent_rejected(self):
        with self.assertRaises(ValueError):
            prepare_history([doc()], "ffffffff-ffff-4fff-8fff-ffffffffffff", START, END)

    def test_duplicate_document_rejected(self):
        with self.assertRaises(ValueError):
            prepare_history([doc(), doc()], AGENT_ID, START, END)

    def test_out_of_period_rejected(self):
        with self.assertRaises(ValueError):
            prepare_history([doc()], AGENT_ID, datetime(2026, 11, 2), END)

    def test_postgres_schema_compiles(self):
        for table in (PurchaseHistoryLine.__table__, PurchaseHistorySyncState.__table__):
            sql = str(CreateTable(table).compile(dialect=postgresql.dialect()))
            self.assertIn("CREATE TABLE", sql)
            self.assertIn(table.name, sql)


class APIPageTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_pages(self):
        async def response(path, params):
            if params["offset"] == 0:
                return {"meta": {"size": 3}, "rows": [{"id": "a"}, {"id": "b"}]}
            return {"meta": {"size": 3}, "rows": [{"id": "c"}]}
        with patch("app.integrations.moysklad.purchase_history._get_json", side_effect=response):
            result = await _pages("/x", {}, max_rows=20, page_size=2)
        self.assertEqual([r["id"] for r in result], ["a", "b", "c"])

    async def test_missing_page_aborts(self):
        async def response(path, params):
            return {"meta": {"size": 2}, "rows": []}
        with patch("app.integrations.moysklad.purchase_history._get_json", side_effect=response):
            with self.assertRaises(RuntimeError):
                await _pages("/x", {}, max_rows=20, page_size=2)

    async def test_exceeded_limit_aborts(self):
        async def response(path, params):
            return {"meta": {"size": 21}, "rows": [{"id": i} for i in range(params["limit"])]}
        with patch("app.integrations.moysklad.purchase_history._get_json", side_effect=response):
            with self.assertRaises(RuntimeError):
                await _pages("/x", {}, max_rows=20, page_size=20)

    async def test_filter_has_agent_and_dates(self):
        urls = []
        async def fake_pages(path, params, **kwargs):
            urls.append((path, params))
            return []
        with patch("app.integrations.moysklad.purchase_history._pages", side_effect=fake_pages):
            documents = await fetch_counterparty_documents(AGENT_ID, START, END)
        self.assertEqual(documents, [])
        self.assertEqual(len(urls), 2)
        self.assertIn(f"counterparty/{AGENT_ID}", urls[0][1]["filter"])
        self.assertIn("isDeleted=false", urls[1][1]["filter"])
        self.assertIn("moment>=", urls[0][1]["filter"])

    async def test_document_positions_fetched(self):
        calls = []
        async def fake_pages(path, params, **kwargs):
            calls.append(path)
            if path.endswith("/positions"):
                return doc().positions
            if path.endswith("/demand"):
                return [doc().payload]
            return []
        with patch("app.integrations.moysklad.purchase_history._pages", side_effect=fake_pages):
            result = await fetch_counterparty_documents(AGENT_ID, START, END)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0].positions), 1)
        self.assertTrue(any(path.endswith("/positions") for path in calls))


if __name__ == "__main__":
    unittest.main()

class PersistenceGuardTests(unittest.IsolatedAsyncioTestCase):
    """Проверяем запреты до изменения истории, без реальной БД."""

    async def test_nonactive_client_is_rejected(self):
        from app.models.client import Client
        from app.services.purchase_history_service import require_verified_client
        session = AsyncMock()
        session.get.return_value = Client(id=172, telegram_id=11, moysklad_id=AGENT_ID, registration_status="pending")
        with self.assertRaises(RuntimeError):
            await require_verified_client(session, 172)

    async def test_missing_link_is_rejected(self):
        from app.models.client import Client
        from app.services.purchase_history_service import require_verified_client
        session = AsyncMock()
        session.get.return_value = Client(id=172, telegram_id=11, moysklad_id=None, registration_status="active")
        with self.assertRaises(RuntimeError):
            await require_verified_client(session, 172)

    async def test_empty_snapshot_cannot_erase_existing_history(self):
        from app.models.client import Client
        from app.services.purchase_history_service import save_history_snapshot, PreparedHistory
        session = AsyncMock()
        session.get.return_value = Client(id=172, telegram_id=11, moysklad_id=AGENT_ID, registration_status="active")
        session.scalar.return_value = 3
        with self.assertRaises(RuntimeError):
            await save_history_snapshot(session, client_id=172, counterparty_id=AGENT_ID,
                                        prepared=PreparedHistory((), 0, 0, 0), start=START, end=END)
        session.execute.assert_not_awaited()

    async def test_changed_counterparty_blocks_write(self):
        from app.models.client import Client
        from app.services.purchase_history_service import save_history_snapshot, PreparedHistory
        session = AsyncMock()
        session.get.return_value = Client(id=172, telegram_id=11, moysklad_id=AGENT_ID, registration_status="active")
        with self.assertRaises(RuntimeError):
            await save_history_snapshot(session, client_id=172,
                                        counterparty_id="ffffffff-ffff-4fff-8fff-ffffffffffff",
                                        prepared=PreparedHistory((), 0, 0, 0), start=START, end=END)
        session.execute.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
