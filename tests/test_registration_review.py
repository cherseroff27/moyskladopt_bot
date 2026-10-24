import asyncio
import secrets

from uuid import uuid4
from unittest.mock import AsyncMock, patch

from sqlalchemy import select

from app.db.database import (
    async_session_factory,
    engine,
)
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.services.registration_review_service import (
    approve_registration,
    reject_registration,
)

TEST_ADMIN_ID = 111222333
TEST_COUNTERPARTY_ID = str(uuid4())


async def create_test_client(
        session,
        telegram_id: int,
) -> Client:
    client = Client(
        telegram_id=telegram_id,
        full_name="Тестовый клиент",
        registration_status="awaiting_verification",
    )

    session.add(client)
    await session.flush()

    return client


async def main():
    base_id = 8_000_000_000_000 + secrets.randbelow(
        1_000_000_000
    )

    async with async_session_factory() as session:
        try:
            # Все тестовые данные создаются
            # внутри одной транзакции.
            approved_client = await create_test_client(
                session, base_id + 1
            )

            rejected_client = await create_test_client(
                session, base_id + 2
            )

            archived_client = await create_test_client(
                session, base_id + 3
            )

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
                    "id": TEST_COUNTERPARTY_ID,
                    "name": "Тестовая организация",
                    "archived": False,
                }

                # ТЕСТ 1. Подтверждение регистрации.
                approved_decision_id = await approve_registration(
                    session=session,
                    client_id=approved_client.id,
                    admin_telegram_id=TEST_ADMIN_ID,
                    counterparty_id=TEST_COUNTERPARTY_ID,
                    verification_method="company_call",
                    comment="Тестовое подтверждение полномочий",
                )

                assert approved_client.registration_status == "active"
                assert approved_client.moysklad_id == TEST_COUNTERPARTY_ID

                print("Тест 1: подтверждение регистрации — OK")

                # ТЕСТ 2. Повторная обработка.
                try:
                    await approve_registration(
                        session=session,
                        client_id=approved_client.id,
                        admin_telegram_id=TEST_ADMIN_ID,
                        counterparty_id=TEST_COUNTERPARTY_ID,
                        verification_method="company_call",
                        comment="Повторное тестовое подтверждение",
                    )
                except ValueError:
                    print("Тест 2: повторная обработка запрещена — OK")
                else:
                    raise AssertionError(
                        "Повторная обработка не была заблокирована"
                    )

                # ТЕСТ 3. Отклонение регистрации.
                rejected_decision_id = await reject_registration(
                    session=session,
                    client_id=rejected_client.id,
                    admin_telegram_id=TEST_ADMIN_ID,
                    reason="Тестовая причина отклонения заявки",
                )

                assert rejected_client.registration_status == "rejected"
                assert rejected_client.moysklad_id is None

                print("Тест 3: отклонение регистрации — OK")

                # ТЕСТ 4. Архивный контрагент.
                mock_counterparty.return_value = {
                    "id": TEST_COUNTERPARTY_ID,
                    "name": "Архивная организация",
                    "archived": True,
                }

                try:
                    await approve_registration(
                        session=session,
                        client_id=archived_client.id,
                        admin_telegram_id=TEST_ADMIN_ID,
                        counterparty_id=TEST_COUNTERPARTY_ID,
                        verification_method="company_call",
                        comment="Тестирование архивного контрагента",
                    )
                except ValueError:
                    print("Тест 4: архивный контрагент запрещён — OK")
                else:
                    raise AssertionError(
                        "Архивный контрагент был допущен"
                    )

            # ТЕСТ 5. Отсутствие административных прав.
            with patch(
                    "app.services.registration_review_service.is_admin",
                    return_value=False,
            ):
                try:
                    await reject_registration(
                        session=session,
                        client_id=archived_client.id,
                        admin_telegram_id=TEST_ADMIN_ID,
                        reason="Попытка несанкционированного отказа",
                    )
                except PermissionError:
                    print("Тест 5: доступ запрещён — OK")
                else:
                    raise AssertionError(
                        "Операция без прав администратора разрешена"
                    )

            # Проверяем записи журнала решений.
            stmt = select(RegistrationDecision).where(
                RegistrationDecision.client_id.in_(
                    [
                        approved_client.id,
                        rejected_client.id,
                        archived_client.id,
                    ]
                )
            )

            decisions = list(
                (await session.scalars(stmt)).all()
            )

            assert len(decisions) == 2
            assert {item.id for item in decisions} == {
                approved_decision_id,
                rejected_decision_id,
            }
            assert {item.decision for item in decisions} == {
                "approved",
                "rejected",
            }

            assert archived_client.registration_status == (
                "awaiting_verification"
            )

            print("Тест 6: журнал решений — OK")

        finally:
            # Даже при ошибке теста отменяем
            # все незавершённые изменения.
            await session.rollback()
            print("\nROLLBACK выполнен.")

    print("Проверки завершены.")


async def run():
    try:
        await main()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
