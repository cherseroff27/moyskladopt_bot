"""B1: модель, количество, статусы, защитные меры и UI-структура.

Для реального e2e используется тестовая PostgreSQL и @socPublicUpdatebot.
"""
from __future__ import annotations

import csv
import io
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy.dialects.postgresql import dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from app.models.supply_request import SupplyRequest, SupplyRequestHistory
from app.services import supply_request_service as service


class SupplyRequestPureTests(unittest.TestCase):
    def test_quantity_whole_and_fractional(self):
        self.assertEqual(service.parse_quantity("12 шт"), (Decimal("12"), "шт"))
        self.assertEqual(service.parse_quantity("2,5 кг"), (Decimal("2.5"), "кг"))
        self.assertEqual(service.parse_quantity("3 коробки"), (Decimal("3"), "коробки"))

    def test_quantity_rejects_missing_unit(self):
        for value in ("12", "ноль", "", "1e3 кг", "2..5 кг", "2 кг; DROP TABLE"):
            with self.subTest(value=value), self.assertRaises(service.RequestError):
                service.parse_quantity(value)

    def test_quantity_rejects_zero_excessive_precision_negative(self):
        for value in ("0 кг", "-1 кг", "1.0001 кг", "1000001 кг"):
            with self.subTest(value=value), self.assertRaises(service.RequestError):
                service.parse_quantity(value)

    def test_name_and_note_sanitization(self):
        self.assertEqual(service.clean_name("   Сыр  для    пиццы  "), "Сыр для пиццы")
        with self.assertRaises(service.RequestError):
            service.clean_note("не сможем", required=True)
        self.assertEqual(service.clean_note("  Спасибо,   уточните  "), "Спасибо, уточните")

    def test_request_id_rejects_negative_and_overflow(self):
        for value in ("-1", "0", "1;drop", "9" * 30):
            with self.subTest(value=value), self.assertRaises(service.RequestError):
                service.validate_request_id(value)

    def test_token_format(self):
        self.assertEqual(service.validate_token("a" * 32), "a" * 32)
        for value in ("a" * 31, "z" * 32, "", "x'*32"):
            with self.assertRaises(service.RequestError):
                service.validate_token(value)

    def test_transitions_cannot_skip_procurement(self):
        self.assertIn("planned", service.TRANSITIONS["new"])
        self.assertNotIn("fulfilled", service.TRANSITIONS["new"])
        self.assertIn("ordered", service.TRANSITIONS["planned"])
        self.assertNotIn("ordered", service.TRANSITIONS["cancelled"])

    def test_cancel_possible_only_before_supplier_order(self):
        self.assertIn("planned", service.CANCELLABLE)
        self.assertNotIn("ordered", service.CANCELLABLE)
        self.assertNotIn("fulfilled", service.CANCELLABLE)

    def test_csv_formula_injection_protection(self):
        for string in ("=1+1", "@SUM(A1)", "+7999", "-1"):
            self.assertTrue(service.export_cell(string).startswith("'"))
        self.assertEqual(service.export_cell("Обычный товар"), "Обычный товар")
        self.assertNotIn("\n", service.export_cell("foo\nbar"))

    def test_export_csv_includes_org_and_moysklad_id(self):
        request = SimpleNamespace(id=1, status="new", product_name="Сыр", moysklad_id="uuid",
                                  quantity=Decimal("5"), unit="кг", warehouse_code="main",
                                  comment="до пятницы", created_at="today")
        client = SimpleNamespace(full_name="Иван", organization_name="Кафе", phone="+799")
        value = service.export_csv([(request, client)])
        table = list(csv.reader(io.StringIO(value.decode("utf-8-sig")), delimiter=";"))
        self.assertIn("UUID товара МойСклад", table[0])
        self.assertEqual(table[1][table[0].index("Организация")], "Кафе")
        self.assertEqual(table[1][table[0].index("Телефон")], "'+799")

    def test_db_constraint_and_foreign_keys(self):
        ddl = str(CreateTable(SupplyRequest.__table__).compile(dialect=dialect()))
        self.assertIn("ck_supply_requests_quantity", ddl)
        self.assertIn("ck_supply_requests_status", ddl)
        self.assertIn("REFERENCES clients", ddl)
        self.assertIn("REFERENCES stock_items", ddl)
        history_ddl = str(CreateTable(SupplyRequestHistory.__table__).compile(dialect=dialect()))
        self.assertIn("REFERENCES supply_requests", history_ddl)

    def test_postgres_unique_open_requests_partial_index(self):
        index = next(i for i in SupplyRequest.__table__.indexes if i.name == "uq_supply_requests_open_catalog")
        ddl = str(CreateIndex(index).compile(dialect=dialect()))
        self.assertIn("UNIQUE INDEX", ddl)
        self.assertIn("status IN", ddl)



class SupplyRequestServiceAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_custom_request_saves_history(self):
        client = SimpleNamespace(id=172)
        session = SimpleNamespace(scalar=AsyncMock(side_effect=[None, 0, 44]), add=Mock())
        with patch.object(service, "require_active_client", AsyncMock(return_value=client)):
            rid, created = await service.create_request(
                session, telegram_id=919216205, product_name="Новые стаканы PET",
                warehouse_code="main", quantity=Decimal("10"), unit="уп",
                comment="поставка на следующей неделе", token="a" * 32,
            )
        self.assertEqual((rid, created), (44, True))
        history = session.add.call_args.args[0]
        self.assertEqual(history.request_id, 44)
        self.assertEqual(history.to_status, "new")

    async def test_create_request_is_idempotent_by_token(self):
        client = SimpleNamespace(id=172)
        session = SimpleNamespace(scalar=AsyncMock(return_value=44), add=Mock())
        with patch.object(service, "require_active_client", AsyncMock(return_value=client)):
            rid, created = await service.create_request(
                session, telegram_id=919216205, product_name="Новые стаканы PET",
                warehouse_code="main", quantity=Decimal("10"), unit="уп",
                comment=None, token="a" * 32,
            )
        self.assertEqual((rid, created), (44, False))
        session.add.assert_not_called()

    async def test_too_many_open_requests_rejected(self):
        client = SimpleNamespace(id=172)
        session = SimpleNamespace(scalar=AsyncMock(side_effect=[None, 30]), add=Mock())
        with patch.object(service, "require_active_client", AsyncMock(return_value=client)):
            with self.assertRaisesRegex(service.RequestError, "30"):
                await service.create_request(
                    session, telegram_id=919216205, product_name="Новые стаканы PET",
                    warehouse_code="main", quantity=Decimal("10"), unit="уп",
                    comment=None, token="a" * 32,
                )
        session.add.assert_not_called()

    async def test_admin_transition_tracks_actor_and_status(self):
        req = SimpleNamespace(id=12, client_id=172, status="planned", staff_comment=None,
                              last_admin_id=None)
        session = SimpleNamespace(scalar=AsyncMock(side_effect=[req, 919216205]), add=Mock())
        obj, telegram_id = await service.admin_transition(
            session, admin_id=500, request_id=12, new_status="ordered",
        )
        self.assertIs(obj, req)
        self.assertEqual(telegram_id, 919216205)
        self.assertEqual(req.status, "ordered")
        self.assertEqual(req.last_admin_id, 500)
        history = session.add.call_args.args[0]
        self.assertEqual(history.from_status, "planned")
        self.assertEqual(history.to_status, "ordered")

    async def test_admin_cannot_skip_stages(self):
        req = SimpleNamespace(id=12, client_id=172, status="new")
        session = SimpleNamespace(scalar=AsyncMock(return_value=req), add=Mock())
        with self.assertRaises(service.RequestError):
            await service.admin_transition(session, admin_id=500, request_id=12, new_status="fulfilled")
        session.add.assert_not_called()

    async def test_decline_requires_reason(self):
        req = SimpleNamespace(id=12, client_id=172, status="new")
        session = SimpleNamespace(scalar=AsyncMock(return_value=req), add=Mock())
        with self.assertRaises(service.RequestError):
            await service.admin_transition(session, admin_id=500, request_id=12, new_status="declined")
        self.assertEqual(req.status, "new")
        session.add.assert_not_called()

    async def test_client_cancellation_appends_history(self):
        req = SimpleNamespace(id=99, status="new")
        session = SimpleNamespace(add=Mock())
        with patch.object(service, "own_request", AsyncMock(return_value=req)):
            out, changed = await service.cancel_own(session, telegram_id=12, request_id=99)
        self.assertTrue(changed)
        self.assertEqual(out.status, "cancelled")
        self.assertEqual(session.add.call_args.args[0].to_status, "cancelled")

    async def test_customer_cannot_cancel_ordered(self):
        req = SimpleNamespace(id=99, status="ordered")
        session = SimpleNamespace(add=Mock())
        with patch.object(service, "own_request", AsyncMock(return_value=req)):
            out, changed = await service.cancel_own(session, telegram_id=12, request_id=99)
        self.assertFalse(changed)
        self.assertEqual(out.status, "ordered")
        session.add.assert_not_called()


if __name__ == "__main__":
    unittest.main()
