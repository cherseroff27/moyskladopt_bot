"""Проверка запрета подтверждения собственной регистрации без живых API и PostgreSQL.

Запуск из корня проекта: python -m unittest tests.test_self_approval_guard -v
"""
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from app.services.registration_review_service import (
    approve_registration,
    ensure_not_self_approval,
)
from app.services.new_counterparty_service import activate_created_counterparty
from app.handlers.admin.new_counterparty import execute_creation


ADMIN_ID = 10001
OTHER_USER_ID = 20002
COUNTERPARTY_ID = str(uuid4())


class SelfApprovalGuardTests(unittest.IsolatedAsyncioTestCase):
    def test_direct_guard(self):
        with self.assertRaisesRegex(PermissionError, "собственную заявку"):
            ensure_not_self_approval(
                client_telegram_id=ADMIN_ID,
                admin_telegram_id=ADMIN_ID,
            )
        ensure_not_self_approval(
            client_telegram_id=OTHER_USER_ID,
            admin_telegram_id=ADMIN_ID,
        )

    async def test_existing_counterparty_self_approval_rejected(self):
        applicant = SimpleNamespace(
            id=5, telegram_id=ADMIN_ID,
            registration_status="awaiting_verification", moysklad_id=None,
        )
        with (
            patch("app.services.registration_review_service.is_admin", return_value=True),
            patch("app.services.registration_review_service.get_counterparty", new_callable=AsyncMock) as api,
            patch("app.services.registration_review_service.get_client_for_review", new_callable=AsyncMock) as load,
            patch("app.services.registration_review_service.create_registration_decision", new_callable=AsyncMock) as decision,
        ):
            api.return_value = {"id": COUNTERPARTY_ID, "archived": False}
            load.return_value = applicant
            with self.assertRaises(PermissionError):
                await approve_registration(
                    session=object(), client_id=5,
                    admin_telegram_id=ADMIN_ID,
                    counterparty_id=COUNTERPARTY_ID,
                    verification_method="in_person",
                    comment="Подтверждённая личная встреча",
                )
            decision.assert_not_awaited()
            self.assertEqual(applicant.registration_status, "awaiting_verification")
            self.assertIsNone(applicant.moysklad_id)

    async def test_new_counterparty_service_self_approval_rejected(self):
        applicant = SimpleNamespace(
            id=5, telegram_id=ADMIN_ID,
            registration_status="awaiting_verification", moysklad_id=None,
        )
        with (
            patch("app.services.new_counterparty_service.is_admin", return_value=True),
            patch("app.services.new_counterparty_service.get_client_for_review", new_callable=AsyncMock) as load,
            patch("app.services.new_counterparty_service.create_registration_decision", new_callable=AsyncMock) as decision,
        ):
            load.return_value = applicant
            with self.assertRaises(PermissionError):
                await activate_created_counterparty(
                    session=object(), client_id=5,
                    admin_telegram_id=ADMIN_ID,
                    counterparty_id=COUNTERPARTY_ID,
                    counterparty_name="Тестовая организация",
                    verification_method="in_person",
                    comment="Подтверждённая личная встреча",
                )
            decision.assert_not_awaited()
            self.assertEqual(applicant.registration_status, "awaiting_verification")
            self.assertIsNone(applicant.moysklad_id)

    async def test_telegram_handler_denies_self_before_post(self):
        applicant = SimpleNamespace(
            id=5, telegram_id=ADMIN_ID,
            registration_status="awaiting_verification", moysklad_id=None,
        )
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={
                "client_id": 5,
                "counterparty_name": "Новый тестовый контрагент",
                "checked_name": "Новый тестовый контрагент",
                "checked_matches": 0,
                "verification_method": "in_person",
                "verification_comment": "Подтверждённая личная встреча",
            }),
            clear=AsyncMock(),
        )
        callback = SimpleNamespace(
            from_user=SimpleNamespace(id=ADMIN_ID),
            answer=AsyncMock(),
            message=SimpleNamespace(edit_text=AsyncMock()),
        )

        @asynccontextmanager
        async def transaction():
            yield

        @asynccontextmanager
        async def fake_session_factory():
            yield SimpleNamespace(begin=transaction)

        with (
            patch("app.handlers.admin.new_counterparty.is_private_admin", return_value=True),
            patch("app.handlers.admin.new_counterparty.async_session_factory", fake_session_factory),
            patch("app.handlers.admin.new_counterparty.get_client_for_review", new_callable=AsyncMock) as load,
            patch("app.handlers.admin.new_counterparty.create_counterparty", new_callable=AsyncMock) as post,
            patch("app.handlers.admin.new_counterparty.activate_created_counterparty", new_callable=AsyncMock) as activate,
        ):
            load.return_value = applicant
            await execute_creation(callback, state)
            post.assert_not_awaited()  # Ключевая гарантия: ничего не создали в МойСклад
            activate.assert_not_awaited()
            state.clear.assert_awaited_once()
            callback.message.edit_text.assert_awaited_once()
            reply = callback.message.edit_text.await_args.args[0]
            self.assertIn("собственную заявку", reply)


if __name__ == "__main__":
    unittest.main()
