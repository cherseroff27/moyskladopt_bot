"""Автоматические проверки отмены отказа в регистрации.

Запуск из корня проекта:
    python run_tests.py -v

ВНИМАНИЕ: используется PostgreSQL из .env. Тестовые записи создаются
в незавершённой транзакции и откатываются (ROLLBACK), но отдельная
тестовая база данных всё равно предпочтительнее.
Вызовов API «МойСклад» в этих тестах нет.
"""

import secrets
import unittest
from unittest.mock import patch

from sqlalchemy import func, select

from app.db.database import async_session_factory, engine
from tests.db_safety import assert_test_database, database_test
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.repositories.registration_decision import create_registration_decision
from app.services.registration_review_service import revoke_registration_rejection


TEST_ADMIN_ID = 111222333
REASON = "Отмена тестового отказа после дополнительной проверки"


@database_test
class RevokeRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Fail closed BEFORE opening a session or issuing SQL.
        assert_test_database(engine)
        # Каждый тест получает отдельную сессию и случайный Telegram ID.
        self.session = async_session_factory()
        self.telegram_id = 8_000_000_000_000 + secrets.randbelow(1_000_000_000)

    async def asyncTearDown(self):
        try:
            # Ни один тест не должен сохранять записи в основную БД.
            await self.session.rollback()
        finally:
            await self.session.close()
            # IsolatedAsyncioTestCase использует новый event loop для каждого теста.
            await engine.dispose()

    async def create_rejected_client(self):
        client = Client(
            telegram_id=self.telegram_id,
            full_name="Тест отмены отказа",
            registration_status="rejected",
        )
        self.session.add(client)
        await self.session.flush()

        original = await create_registration_decision(
            session=self.session,
            client_id=client.id,
            admin_telegram_id=TEST_ADMIN_ID,
            decision="rejected",
            comment="Тестовое отклонение регистрационной заявки",
        )
        return client, original

    async def revoke(self, client_id, original_decision_id, *, reason=REASON, is_admin=True):
        with patch(
            "app.services.registration_review_service.is_admin",
            return_value=is_admin,
        ):
            return await revoke_registration_rejection(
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

    async def test_01_revoke_rejection_changes_status_and_preserves_history(self):
        client, original = await self.create_rejected_client()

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
        self.assertEqual([d.decision for d in decisions], ["rejected", "rejection_revoked"])
        self.assertEqual(decisions[0].id, original.id)
        self.assertEqual(decisions[1].id, revoked_id)
        self.assertEqual(decisions[1].admin_telegram_id, TEST_ADMIN_ID)
        self.assertIn(str(original.id), decisions[1].comment)
        self.assertIn(REASON, decisions[1].comment)
        self.assertEqual(decisions[0].comment, "Тестовое отклонение регистрационной заявки")

    async def test_02_cannot_revoke_rejection_twice(self):
        client, original = await self.create_rejected_client()
        await self.revoke(client.id, original.id)

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "awaiting_verification")
        self.assertEqual(await self.decision_count(client.id), 2)

    async def test_03_wrong_original_decision_id_is_rejected(self):
        client, original = await self.create_rejected_client()

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id + 10000)

        self.assertEqual(client.registration_status, "rejected")
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_04_only_last_rejection_can_be_revoked(self):
        client, original = await self.create_rejected_client()
        latest = await create_registration_decision(
            session=self.session,
            client_id=client.id,
            admin_telegram_id=TEST_ADMIN_ID,
            decision="rejected",
            comment="Более поздний тестовый отказ",
        )
        self.assertNotEqual(original.id, latest.id)

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "rejected")
        self.assertEqual(await self.decision_count(client.id), 2)

    async def test_05_non_rejected_client_cannot_be_revoked(self):
        client, original = await self.create_rejected_client()
        client.registration_status = "awaiting_verification"
        await self.session.flush()

        with self.assertRaises(ValueError):
            await self.revoke(client.id, original.id)

        self.assertEqual(client.registration_status, "awaiting_verification")
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_06_admin_permissions_are_required(self):
        client, original = await self.create_rejected_client()

        with self.assertRaises(PermissionError):
            await self.revoke(client.id, original.id, is_admin=False)

        self.assertEqual(client.registration_status, "rejected")
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_07_invalid_reason_is_rejected(self):
        client, original = await self.create_rejected_client()

        for reason in ("", "коротко", "x" * 1001):
            with self.subTest(reason_length=len(reason)):
                with self.assertRaises(ValueError):
                    await self.revoke(client.id, original.id, reason=reason)

        self.assertEqual(client.registration_status, "rejected")
        self.assertEqual(await self.decision_count(client.id), 1)

    async def test_08_invalid_or_missing_client_id_is_rejected(self):
        client, original = await self.create_rejected_client()

        for bad_client_id in (0, -1, client.id + 100000):
            with self.subTest(client_id=bad_client_id):
                with self.assertRaises(ValueError):
                    await self.revoke(bad_client_id, original.id)

        self.assertEqual(client.registration_status, "rejected")
        self.assertEqual(await self.decision_count(client.id), 1)


if __name__ == "__main__":
    unittest.main()
