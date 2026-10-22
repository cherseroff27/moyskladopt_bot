import asyncio

from app.db.database import async_session_factory
from app.services.client_service import start_registration


TEST_TELEGRAM_ID = 987654321


async def main():
    for attempt in range(1, 4):
        async with async_session_factory() as session:
            async with session.begin():
                client = await start_registration(
                    session,
                    TEST_TELEGRAM_ID,
                )

                print(
                    f"Попытка {attempt}: "
                    f"id={client.id}, "
                    f"telegram_id={client.telegram_id}, "
                    f"status={client.registration_status}"
                )


if __name__ == "__main__":
    asyncio.run(main())
