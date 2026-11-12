"""Без Telegram, HTTP и реальной БД: проверки правил подписки и SQL-запросов."""
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy.dialects import postgresql

from app.models.stock_subscription import StockSubscription
from app.services.stock_subscription_service import (
    LIST_LIMIT,
    SubscriptionAccessError,
    add_subscription,
    clean_search_term,
    display_quantity,
    escape_like,
    find_items,
    list_subscriptions,
    parse_stock_id,
    remove_subscription,
    require_active_client,
)

STOCK_ID = "f325caf9-20b0-11ee-0a80-13e3000ff1d2"


def fake_session(*scalars, result=None):
    session = Mock()
    session.scalar = AsyncMock(side_effect=list(scalars))
    session.scalars = AsyncMock(return_value=Mock(all=lambda: result if result is not None else []))
    session.execute = AsyncMock(return_value=Mock(all=lambda: result if result is not None else []))
    return session


def client(status="active"):
    return SimpleNamespace(id=172, telegram_id=919216205, registration_status=status)


class RulesTests(unittest.TestCase):
    def test_01_normalize_search(self):
        self.assertEqual(clean_search_term("  сыр   моцарелла \n"), "сыр моцарелла")

    def test_02_empty_short_or_long_search(self):
        for value in ("", "x", " ", "x" * 81):
            with self.subTest(value=value), self.assertRaises(ValueError):
                clean_search_term(value)

    def test_03_escape_search_wildcards(self):
        self.assertEqual(escape_like("10%_!"), "10!%!_!!")

    def test_04_uuid_normalization(self):
        self.assertEqual(parse_stock_id(STOCK_ID.upper()), STOCK_ID)

    def test_05_bad_uuid(self):
        for value in ("", "not-uuid", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_stock_id(value)

    def test_06_quantity_format(self):
        self.assertEqual(display_quantity(Decimal("25.000000")), "25")
        self.assertEqual(display_quantity(Decimal("2.750000")), "2,75")
        self.assertEqual(display_quantity(Decimal("0.000000")), "0")

    def test_07_unique_constraint(self):
        self.assertIn("uq_stock_subscriptions_client_item", [c.name for c in StockSubscription.__table__.constraints])

    def test_08_fk_contract(self):
        fk = {f"{fk.parent.name}:{fk.column.table.name}" for fk in StockSubscription.__table__.foreign_keys}
        self.assertEqual(fk, {"client_id:clients", "moysklad_id:stock_items"})


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_09_active_client(self):
        session = fake_session(client())
        result = await require_active_client(session, 919216205)
        self.assertEqual(result.id, 172)
        self.assertEqual(session.scalar.await_count, 1)

    async def test_10_rejected_client_denied(self):
        for status in ("pending", "awaiting_verification", "rejected"):
            with self.subTest(status=status), self.assertRaises(SubscriptionAccessError):
                await require_active_client(fake_session(client(status)), 919216205)

    async def test_11_unknown_client_denied(self):
        with self.assertRaises(SubscriptionAccessError):
            await require_active_client(fake_session(None), 919216205)

    async def test_12_invalid_telegram_id_denied_before_query(self):
        for value in (-1, 0, True, "100"):
            s = fake_session()
            with self.subTest(value=value), self.assertRaises(SubscriptionAccessError):
                await require_active_client(s, value)
            s.scalar.assert_not_awaited()

    async def test_13_find_matches_name_and_article_literal(self):
        s = fake_session(result=[])
        await find_items(s, "10%_сыр")
        stmt = s.scalars.await_args.args[0]
        compiled = stmt.compile(dialect=postgresql.dialect())
        self.assertTrue(any(v == "%10!%!_сыр%" for v in compiled.params.values()))
        self.assertIn("ILIKE", str(compiled))
        self.assertIn("ESCAPE", str(compiled))
        self.assertIn("stock_items.article", str(compiled))

    async def test_14_find_limit_validation(self):
        for n in (0, 11, True):
            with self.subTest(limit=n), self.assertRaises(ValueError):
                await find_items(fake_session(), "молоко", limit=n)

    async def test_15_add_new_subscription(self):
        s = fake_session(client(), STOCK_ID, 123)
        self.assertTrue(await add_subscription(s, 919216205, STOCK_ID))
        stmt = s.scalar.await_args.args[0]
        self.assertIn("ON CONFLICT ON CONSTRAINT uq_stock_subscriptions_client_item DO NOTHING", str(stmt.compile(dialect=postgresql.dialect())))
        self.assertEqual(s.scalar.await_count, 3)

    async def test_16_add_again_is_idempotent(self):
        s = fake_session(client(), STOCK_ID, None)
        self.assertFalse(await add_subscription(s, 919216205, STOCK_ID))

    async def test_17_missing_item_does_not_insert(self):
        s = fake_session(client(), None)
        with self.assertRaises(ValueError):
            await add_subscription(s, 919216205, STOCK_ID)
        self.assertEqual(s.scalar.await_count, 2)

    async def test_18_inactive_user_cannot_insert(self):
        s = fake_session(client("rejected"))
        with self.assertRaises(SubscriptionAccessError):
            await add_subscription(s, 919216205, STOCK_ID)
        self.assertEqual(s.scalar.await_count, 1)

    async def test_19_remove_present(self):
        s = fake_session(client(), 1)
        self.assertTrue(await remove_subscription(s, 919216205, STOCK_ID))
        stmt = s.scalar.await_args.args[0]
        self.assertIn("DELETE FROM stock_subscriptions", str(stmt.compile(dialect=postgresql.dialect())))

    async def test_20_remove_missing_is_idempotent(self):
        self.assertFalse(await remove_subscription(fake_session(client(), None), 919216205, STOCK_ID))

    async def test_21_bad_uuid_prevents_mutation(self):
        s = fake_session(client())
        with self.assertRaises(ValueError):
            await remove_subscription(s, 919216205, "wrong")
        self.assertEqual(s.scalar.await_count, 1)

    async def test_22_list_only_for_active(self):
        s = fake_session(client(), result=[])
        self.assertEqual(await list_subscriptions(s, 919216205), [])
        self.assertEqual(s.execute.await_count, 1)

    async def test_23_list_denied_if_inactive(self):
        s = fake_session(client("rejected"))
        with self.assertRaises(SubscriptionAccessError):
            await list_subscriptions(s, 919216205)
        s.execute.assert_not_awaited()

    async def test_24_list_page_offset(self):
        s = fake_session(client(), result=[])
        await list_subscriptions(s, 919216205, page=3)
        stmt = s.execute.await_args.args[0]
        compiled = stmt.compile(dialect=postgresql.dialect())
        self.assertIn(LIST_LIMIT + 1, compiled.params.values())
        self.assertIn((3 - 1) * LIST_LIMIT, compiled.params.values())

    async def test_25_bad_page(self):
        for value in (0, -1, 201, True, "1"):
            with self.subTest(page=value), self.assertRaises(ValueError):
                await list_subscriptions(fake_session(client()), 919216205, page=value)


if __name__ == "__main__":
    unittest.main()
