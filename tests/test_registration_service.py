"""Tests for start_registration(): idempotency and input validation.

Run from the project root:
    python run_tests.py -v

IMPORTANT: The database integration tests use the DB configured in .env.
They never commit and roll back their own changes. Prefer a dedicated test DB.
"""

import secrets
import unittest

from sqlalchemy import func, select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.services.client_service import start_registration


@database_test
class RegistrationServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        self.session = async_session_factory()
        # Use a fresh Telegram ID instead of the fixed ID in the old script.
        self.telegram_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)

    async def asyncTearDown(self):
        try:
            # No changes from these tests should be committed to PostgreSQL.
            await self.session.rollback()
        finally:
            await self.session.close()
            # Each IsolatedAsyncioTestCase method has a separate event loop.
            await engine.dispose()

    async def test_01_creates_pending_client(self):
        client = await start_registration(
            session=self.session,
            telegram_id=self.telegram_id,
        )

        self.assertIsInstance(client.id, int)
        self.assertGreater(client.id, 0)
        self.assertEqual(client.telegram_id, self.telegram_id)
        self.assertEqual(client.registration_status, "pending")

    async def test_02_repeated_registration_does_not_duplicate_client(self):
        # The old test executed registration three times, but committed each
        # attempt. Keep that scenario while making the test reversible.
        clients = []
        for _ in range(3):
            client = await start_registration(
                session=self.session,
                telegram_id=self.telegram_id,
            )
            clients.append(client)

        self.assertEqual(len({client.id for client in clients}), 1)
        self.assertEqual(clients[-1].registration_status, "pending")

        count = await self.session.scalar(
            select(func.count())
            .select_from(Client)
            .where(Client.telegram_id == self.telegram_id)
        )
        self.assertEqual(count, 1)

    async def test_03_invalid_telegram_id_is_rejected(self):
        for invalid_id in (0, -1):
            with self.subTest(telegram_id=invalid_id):
                with self.assertRaises(ValueError):
                    await start_registration(
                        session=self.session,
                        telegram_id=invalid_id,
                    )


if __name__ == "__main__":
    unittest.main()
