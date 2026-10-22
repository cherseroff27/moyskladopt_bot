import asyncio

from app.db.database import async_session_factory
from app.repositories.client import (
    create_client,
    get_client_by_telegram_id,
)


TEST_TELEGRAM_ID = 123456789


async def main():
    async with async_session_factory() as session:
        async with session.begin():

            client = await get_client_by_telegram_id(
                session,
                TEST_TELEGRAM_ID,
            )

            if client is None:
                client = await create_client(
                    session,
                    TEST_TELEGRAM_ID,
                )

                print("Создан новый клиент.")
            else:
                print("Клиент уже существует.")

            print(f"ID в PostgreSQL: {client.id}")
            print(f"Telegram ID: {client.telegram_id}")
            print(f"Статус: {client.registration_status}")

    # Повторно читаем запись в новой сессии.
    async with async_session_factory() as session:
        client = await get_client_by_telegram_id(
            session,
            TEST_TELEGRAM_ID,
        )

        if client is not None:
            print("\nПроверка после сохранения:")
            print(f"Клиент найден, ID: {client.id}")


if __name__ == "__main__":
    asyncio.run(main())
