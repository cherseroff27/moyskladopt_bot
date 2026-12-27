"""Integration tests for admin review: PostgreSQL rollback, MoySklad mocked.

Run from the project root:
    python run_tests.py -v

WARNING: These tests connect to the database configured in the project's .env.
They roll back their own changes, but should preferably run against a test DB.
"""

import secrets
import unittest
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from sqlalchemy import select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.services.registration_review_service import (
    approve_registration,
    reject_registration,
)


TEST_ADMIN_ID = 111222333


@database_test
class RegistrationReviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        # Each test uses its own PostgreSQL session and transaction.
        self.session = async_session_factory()
        self.counterparty_id = str(uuid4())
        self.base_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)
        self._client_offset = 0

    async def asyncTearDown(self):
        try:
            # Never commit test clients or admin decisions.
            await self.session.rollback()
        finally:
            await self.session.close()
            # IsolatedAsyncioTestCase creates a new event loop per test;
            # dispose asyncpg connections before switching event loops.
            await engine.dispose()

    async def create_client(self) -> Client:
        self._client_offset += 1
        client = Client(
            telegram_id=self.base_id + self._client_offset,
            full_name="Тестовый клиент",
            registration_status="awaiting_verification",
        )
        self.session.add(client)
        await self.session.flush()
        return client

    async def approve_client(self, client: Client, *, archived: bool = False) -> int:
        # No real calls to MoySklad, including archived-counterparty checks.
        with (
            patch(
                "app.services.registration_review_service.is_admin",
                return_value=True,
            ),
            patch(
                "app.services.registration_review_service.get_counterparty",
                new_callable=AsyncMock,
            ) as mock_counterparty,
        ):
            mock_counterparty.return_value = {
                "id": self.counterparty_id,
                "name": "Тестовая организация",
                "archived": archived,
            }
            return await approve_registration(
                session=self.session,
                client_id=client.id,
                admin_telegram_id=TEST_ADMIN_ID,
                counterparty_id=self.counterparty_id,
                verification_method="company_call",
                comment="Тестовое подтверждение полномочий",
            )

    async def reject_client(self, client: Client) -> int:
        with patch(
            "app.services.registration_review_service.is_admin",
            return_value=True,
        ):
            return await reject_registration(
                session=self.session,
                client_id=client.id,
                admin_telegram_id=TEST_ADMIN_ID,
                reason="Тестовая причина отклонения заявки",
            )

    async def test_01_approve_registration(self):
        client = await self.create_client()

        decision_id = await self.approve_client(client)

        self.assertIsInstance(decision_id, int)
        self.assertEqual(client.registration_status, "active")
        self.assertEqual(client.moysklad_id, self.counterparty_id)

    async def test_02_repeat_approval_is_forbidden(self):
        client = await self.create_client()
        await self.approve_client(client)

        with self.assertRaises(ValueError):
            await self.approve_client(client)

    async def test_03_reject_registration(self):
        client = await self.create_client()

        decision_id = await self.reject_client(client)

        self.assertIsInstance(decision_id, int)
        self.assertEqual(client.registration_status, "rejected")
        self.assertIsNone(client.moysklad_id)

    async def test_04_archived_counterparty_is_forbidden(self):
        client = await self.create_client()

        with self.assertRaises(ValueError):
            await self.approve_client(client, archived=True)

        self.assertEqual(client.registration_status, "awaiting_verification")
        self.assertIsNone(client.moysklad_id)

    async def test_05_admin_permissions_required(self):
        client = await self.create_client()

        with patch(
            "app.services.registration_review_service.is_admin",
            return_value=False,
        ):
            with self.assertRaises(PermissionError):
                await reject_registration(
                    session=self.session,
                    client_id=client.id,
                    admin_telegram_id=TEST_ADMIN_ID,
                    reason="Попытка несанкционированного отказа",
                )

        self.assertEqual(client.registration_status, "awaiting_verification")

    async def test_06_registration_decision_log(self):
        approved_client = await self.create_client()
        rejected_client = await self.create_client()
        archived_client = await self.create_client()

        approved_id = await self.approve_client(approved_client)
        rejected_id = await self.reject_client(rejected_client)
        with self.assertRaises(ValueError):
            await self.approve_client(archived_client, archived=True)

        stmt = select(RegistrationDecision).where(
            RegistrationDecision.client_id.in_(
                [approved_client.id, rejected_client.id, archived_client.id]
            )
        )
        decisions = list((await self.session.scalars(stmt)).all())

        self.assertEqual(len(decisions), 2)
        self.assertEqual({item.id for item in decisions}, {approved_id, rejected_id})
        self.assertEqual({item.decision for item in decisions}, {"approved", "rejected"})
        self.assertEqual(archived_client.registration_status, "awaiting_verification")


if __name__ == "__main__":
    unittest.main()
