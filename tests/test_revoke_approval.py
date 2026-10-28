
import asyncio
import secrets

from unittest.mock import patch
from uuid import uuid4

from app.db.database import (
    async_session_factory,
    engine,
)
from app.models.client import Client
from app.repositories.registration_decision import (
    create_registration_decision,
)
from app.services.registration_review_service import (
    revoke_registration_approval,
)


async def main():
    telegram_id = (
        8_000_000_000_000
        + secrets.randbelow(1_000_000_000)
    )

    counterparty_id = str(uuid4())

    async with async_session_factory() as session:
        try:
            client = Client(
                telegram_id=telegram_id,
                full_name="Тест отмены регистрации",
                registration_status="active",
                moysklad_id=counterparty_id,
            )

            session.add(client)
            await session.flush()

            original = await create_registration_decision(
                session=session,
                client_id=client.id,
                admin_telegram_id=111222333,
                decision="approved",
                moysklad_id=counterparty_id,
                verification_method="company_call",
                comment="Тестовое подтверждение",
            )

            with patch(
                "app.services.registration_review_service.is_admin",
                return_value=True,
            ):
                new_decision_id = (
                    await revoke_registration_approval(
                        session=session,
                        client_id=client.id,
                        original_decision_id=original.id,
                        admin_telegram_id=111222333,
                        reason="Отмена тестового подтверждения",
                    )
                )

            assert client.registration_status == (
                "awaiting_verification"
            )

            assert client.moysklad_id is None

            print("Отмена подтверждения — OK")
            print("Новая запись журнала:", new_decision_id)

        finally:
            await session.rollback()
            print("ROLLBACK выполнен")


async def run():
    try:
        await main()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
