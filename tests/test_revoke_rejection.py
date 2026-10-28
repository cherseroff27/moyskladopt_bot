
import asyncio
import secrets

from unittest.mock import patch
from sqlalchemy import select

from app.db.database import async_session_factory, engine
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision

from app.repositories.registration_decision import (
    create_registration_decision,
)

from app.services.registration_review_service import (
    revoke_registration_rejection,
)


TEST_ADMIN_ID = 111222333


async def main():
    telegram_id = (
        8_000_000_000_000
        + secrets.randbelow(1_000_000_000)
    )

    async with async_session_factory() as session:
        try:
            client = Client(
                telegram_id=telegram_id,
                full_name="Тест отмены отказа",
                registration_status="rejected",
            )

            session.add(client)
            await session.flush()

            original = await create_registration_decision(
                session=session,
                client_id=client.id,
                admin_telegram_id=TEST_ADMIN_ID,
                decision="rejected",
                comment="Тестовый отказ при регистрации",
            )

            with patch(
                "app.services.registration_review_service.is_admin",
                return_value=True,
            ):
                new_decision_id = (
                    await revoke_registration_rejection(
                        session=session,
                        client_id=client.id,
                        original_decision_id=original.id,
                        admin_telegram_id=TEST_ADMIN_ID,
                        reason="Отмена тестового отказа",
                    )
                )

                assert client.registration_status == (
                    "awaiting_verification"
                )
                assert client.moysklad_id is None

                print("Тест 1: отмена отказа — OK")

                # Повторная отмена должна быть запрещена.
                try:
                    await revoke_registration_rejection(
                        session=session,
                        client_id=client.id,
                        original_decision_id=original.id,
                        admin_telegram_id=TEST_ADMIN_ID,
                        reason="Повторная отмена отказа",
                    )
                except ValueError:
                    print("Тест 2: повторная отмена запрещена — OK")
                else:
                    raise AssertionError(
                        "Повторная отмена была разрешена"
                    )

            decisions = list(
                (
                    await session.scalars(
                        select(RegistrationDecision).where(
                            RegistrationDecision.client_id == client.id
                        )
                    )
                ).all()
            )

            assert len(decisions) == 2
            assert {d.decision for d in decisions} == {
                "rejected",
                "rejection_revoked",
            }

            assert any(
                d.id == new_decision_id for d in decisions
            )

            print("Тест 3: история решений сохранена — OK")

        finally:
            await session.rollback()
            print("\nROLLBACK выполнен")


async def run():
    try:
        await main()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
