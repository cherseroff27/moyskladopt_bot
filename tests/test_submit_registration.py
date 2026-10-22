
import asyncio

from app.db.database import async_session_factory
from app.repositories.client import get_client_by_telegram_id
from app.services.client_service import submit_registration


TEST_TELEGRAM_ID = 987654321


async def main():
    # Шаг 1. Заполняем анкету клиента.
    async with async_session_factory() as session:
        async with session.begin():

            client = await submit_registration(
                session=session,
                telegram_id=TEST_TELEGRAM_ID,
                full_name="Иван Тестовый",
                phone="+79990000000",
                business_type="Кафе",
                organization_name="Тестовое кафе",
            )

            print("Анкета отправлена на проверку.")
            print(f"ID клиента: {client.id}")
            print(f"Статус: {client.registration_status}")

    # Шаг 2. Открываем новую сессию
    # и проверяем сохранённые данные.
    async with async_session_factory() as session:

        client = await get_client_by_telegram_id(
            session,
            TEST_TELEGRAM_ID,
        )

        assert client is not None
        assert client.full_name == "Иван Тестовый"
        assert client.phone == "+79990000000"
        assert client.business_type == "Кафе"
        assert client.organization_name == "Тестовое кафе"
        assert client.registration_status == "awaiting_verification"

        print("\nПроверка данных в PostgreSQL:")
        print(f"Имя: {client.full_name}")
        print(f"Телефон: {client.phone}")
        print(f"Вид деятельности: {client.business_type}")
        print(f"Организация: {client.organization_name}")
        print(f"Статус: {client.registration_status}")
        print("\nВсе проверки пройдены успешно!")


if __name__ == "__main__":
    asyncio.run(main())
