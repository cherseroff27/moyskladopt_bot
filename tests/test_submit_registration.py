"""Integration tests for submitting a registration application.

Run from the project root:
    python run_tests.py -v

IMPORTANT: These tests use PostgreSQL configured in .env. They never
commit their writes and roll back each test. Prefer a separate test DB.
"""

import secrets
import unittest

from sqlalchemy import func, select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.repositories.client import get_client_by_telegram_id
from app.services.client_service import start_registration, submit_registration


@database_test
class SubmitRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        self.session = async_session_factory()
        self.telegram_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)

    async def asyncTearDown(self):
        try:
            # Never leave the temporary client/application in PostgreSQL.
            await self.session.rollback()
        finally:
            await self.session.close()
            # IsolatedAsyncioTestCase uses a separate event loop per test.
            await engine.dispose()

    async def _submit(self, **overrides):
        fields = {
            "full_name": "Иван Тестовый",
            "phone": "+79990000000",
            "business_type": "Кафе",
            "organization_name": "Тестовое кафе",
        }
        fields.update(overrides)
        return await submit_registration(
            session=self.session,
            telegram_id=self.telegram_id,
            **fields,
        )

    async def test_01_submit_updates_all_fields_and_status(self):
        pending_client = await start_registration(self.session, self.telegram_id)
        self.assertEqual(pending_client.registration_status, "pending")

        submitted = await self._submit()

        self.assertEqual(submitted.id, pending_client.id)
        self.assertEqual(submitted.full_name, "Иван Тестовый")
        self.assertEqual(submitted.phone, "+79990000000")
        self.assertEqual(submitted.business_type, "Кафе")
        self.assertEqual(submitted.organization_name, "Тестовое кафе")
        self.assertEqual(submitted.registration_status, "awaiting_verification")

        # Read through the repository while the transaction is still open.
        found = await get_client_by_telegram_id(self.session, self.telegram_id)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, submitted.id)
        self.assertEqual(found.registration_status, "awaiting_verification")

        count = await self.session.scalar(
            select(func.count())
            .select_from(Client)
            .where(Client.telegram_id == self.telegram_id)
        )
        self.assertEqual(count, 1)

    async def test_02_submit_strips_surrounding_whitespace(self):
        await start_registration(self.session, self.telegram_id)
        submitted = await self._submit(
            full_name="  Иван Тестовый  ",
            phone="  +79990000000  ",
            business_type="  Кафе  ",
            organization_name="  Тестовое кафе  ",
        )

        self.assertEqual(submitted.full_name, "Иван Тестовый")
        self.assertEqual(submitted.phone, "+79990000000")
        self.assertEqual(submitted.business_type, "Кафе")
        self.assertEqual(submitted.organization_name, "Тестовое кафе")
        self.assertEqual(submitted.registration_status, "awaiting_verification")

    async def test_03_unknown_client_cannot_submit(self):
        with self.assertRaisesRegex(ValueError, "Клиент не найден"):
            await self._submit()

        found = await get_client_by_telegram_id(self.session, self.telegram_id)
        self.assertIsNone(found)

    async def test_04_submitted_application_cannot_be_submitted_again(self):
        await start_registration(self.session, self.telegram_id)
        first = await self._submit()
        client_id = first.id

        with self.assertRaisesRegex(ValueError, "состоянии заполнения"):
            await self._submit(full_name="Изменённое имя")

        found = await get_client_by_telegram_id(self.session, self.telegram_id)
        self.assertEqual(found.id, client_id)
        self.assertEqual(found.full_name, "Иван Тестовый")
        self.assertEqual(found.registration_status, "awaiting_verification")

    async def test_05_invalid_required_fields_are_rejected(self):
        await start_registration(self.session, self.telegram_id)

        invalid_fields = (
            ("full_name", "   "),
            ("full_name", "И" * 151),
            ("phone", "   "),
            ("phone", "1" * 31),
            ("business_type", "   "),
            ("business_type", "К" * 101),
            ("organization_name", "   "),
            ("organization_name", "О" * 201),
        )
        for field, invalid_value in invalid_fields:
            with self.subTest(field=field, length=len(invalid_value)):
                with self.assertRaises(ValueError):
                    await self._submit(**{field: invalid_value})

        # Invalid attempts must not move the application out of "pending".
        found = await get_client_by_telegram_id(self.session, self.telegram_id)
        self.assertEqual(found.registration_status, "pending")
        self.assertIsNone(found.full_name)
        self.assertIsNone(found.phone)
        self.assertIsNone(found.business_type)
        self.assertIsNone(found.organization_name)


if __name__ == "__main__":
    unittest.main()
