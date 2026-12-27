"""Проверки отмены подтверждения регистрации.

Запуск из корня проекта:
    python run_tests.py -v

ВНИМАНИЕ: используется PostgreSQL, настроенный в .env. Тесты создают
временные записи и выполняют ROLLBACK, но отдельная тестовая БД безопаснее.
Запросов к реальному API «МойСклад» эти тесты не выполняют.
"""

import secrets
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import func, select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.repositories.registration_decision import create_registration_decision
from app.services.registration_review_service import revoke_registration_approval


TEST_ADMIN_ID = 111222333
REASON = "Отмена тестового подтверждения по результатам проверки"


@database_test
class RevokeApprovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        self.session = async_session_factory()
        self.telegram_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)
        self.counterparty_id = str(uuid4())

    async def asyncTearDown(self):
        try:
            # Данные теста никогда не сохраняются через COMMIT.
            await self.session.rollback()
        finally:
            await self.session.close()
            # Отдельный event loop для каждого IsolatedAsyncioTestCase.
            await engine.dispose()

    async def create_approved_client(self):
        client = Client(
            telegram_id=self.telegram_id,
            full_name="Тест отмены подтверждения",
            registration_status="active",
            moysklad_id=self.counterparty_id,
        )
        self.session.add(client)
        await self.session.flush()

        original = await create_registration_decision(
            session=self.session,
            client_id=client.id,
            admin_telegram_id=TEST_ADMIN_ID,
            decision="approved",
            moysklad_id=self.counterparty_id,
            verification_method="company_call",
            comment="Тестовое подтверждение полномочий",
        )
        return client, original

    async def revoke(self, client_id, original_decision_id, *, reason=REASON, is_admin=True):
        with patch(
            "app.services.registration_review_service.is_admin",
            return_value=is_admin,
        ):
            return await revoke_registration_approval(
                session=self.session,
                client_id=client_id,
                original_decision_id=original_decision_id,
                admin_telegram_id=TEST_ADMIN_ID,
                reason=reason,
            )

    async def decision_count(self, client_id):
        return await self.session.scalar(
            select(func.count())
            .select_from(RegistrationDecision)
            .where(RegistrationDecision.client_id == client_id)
        )

    async def test_01_revoke_approval_changes_status_and_preserves_history(self):
        client, original = await self.create_approved_client()

        revoked_id = await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "awaiting_verification")
        self.assertIsNone(client.moysklad_id)
        self.assertNotEqual(revoked_id, original.id)

        decisions = list((await self.session.scalars(
            select(RegistrationDecision)
            .where(RegistrationDecision.client_id == client.id)
            .order_by(RegistrationDecision.id)
        )).all())

        self.assertEqual(len(decisions), 2)
        self.assertEqual([d.decision for d in decisions], ["approved", "approval_revoked"])
        self.assertEqual(decisions[0].id, original.id)
        self.assertEqual(decisions[1].id, revoked_id)
        self.assertEqual(decisions[1].moysklad_id, self.counterparty_id)
        self.assertEqual(decisions[1].admin_telegram_id, TEST_ADMIN_ID)
        self.assertIn(str(original.id), decisions[1].comment)
        self.assertIn(REASON, decisions[1].comment)

    async def test_02_cannot_revoke_approval_twice(self):
        client, original = await self.create_approved_client()
        await self.revoke(client.id, original.id)

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "awaiting_verification")
        self.assertEqual(await self.decision_count(client.id), 2)

    async def test_03_wrong_original_decision_id_is_rejected(self):
        client, original = await self.create_approved_client()

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id + 10000)

        self.assertEqual(client.registration_status, "active")
        self.assertEqual(client.moysklad_id, self.counterparty_id)
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_04_counterparty_mismatch_is_rejected(self):
        client, original = await self.create_approved_client()
        client.moysklad_id = str(uuid4())
        await self.session.flush()

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "active")
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_05_non_active_client_cannot_be_revoked(self):
        client, original = await self.create_approved_client()
        client.registration_status = "awaiting_verification"
        await self.session.flush()

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_06_admin_permissions_are_required(self):
        client, original = await self.create_approved_client()

        with self.assertRaises(PermissionError):
            await self.revoke(client.id, original.id, is_admin=False)

        self.assertEqual(client.registration_status, "active")
        self.assertEqual(client.moysklad_id, self.counterparty_id)
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_07_invalid_reason_is_rejected(self):
        client, original = await self.create_approved_client()

        for reason in ("", "коротко", "x" * 1001):
            with self.subTest(reason_length=len(reason)):
                with self.assertRaises(ValueError):
                    await self.revoke(client.id, original.id, reason=reason)

        self.assertEqual(client.registration_status, "active")
        self.assertEqual(client.moysklad_id, self.counterparty_id)
        self.assertEqual(await self.decision_count(client.id), 1)


if __name__ == "__main__":
    unittest.main()
