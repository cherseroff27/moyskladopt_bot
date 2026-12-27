"""Integration tests for the PostgreSQL client repository.

Run from the project root:
    python run_tests.py -v

IMPORTANT: These tests use the database configured in .env. They write
uncommitted test rows and roll back after each test. A dedicated test
PostgreSQL database is recommended.
"""

import secrets
import unittest

from sqlalchemy import func, select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.repositories.client import (
    create_client,
    get_client_by_telegram_id,
    get_or_create_client,
)


@database_test
class ClientRepositoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        self.session = async_session_factory()
        # A unique ID prevents collisions with existing records.
        self.telegram_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)

    async def asyncTearDown(self):
        try:
            # Neither the client nor its related test data is committed.
            await self.session.rollback()
        finally:
            await self.session.close()
            # Each test uses its own asyncio loop.
            await engine.dispose()

    async def test_01_unknown_telegram_id_returns_none(self):
        client = await get_client_by_telegram_id(
            self.session,
            self.telegram_id,
        )
        self.assertIsNone(client)

    async def test_02_create_and_find_client(self):
        client = await create_client(
            self.session,
            self.telegram_id,
        )
        self.assertIsInstance(client.id, int)
        self.assertGreater(client.id, 0)
        self.assertEqual(client.telegram_id, self.telegram_id)
        self.assertEqual(client.registration_status, "pending")

        found = await get_client_by_telegram_id(
            self.session,
            self.telegram_id,
        )
        self.assertIsNotNone(found)
        self.assertEqual(found.id, client.id)

    async def test_03_get_or_create_does_not_duplicate_client(self):
        first = await get_or_create_client(self.session, self.telegram_id)
        second = await get_or_create_client(self.session, self.telegram_id)
        self.assertEqual(first.id, second.id)

        count = await self.session.scalar(
            select(func.count())
            .select_from(Client)
            .where(Client.telegram_id == self.telegram_id)
        )
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
