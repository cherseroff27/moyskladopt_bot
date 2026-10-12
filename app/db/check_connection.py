import asyncio

from sqlalchemy import text

from app.db.database import engine


async def check_database_connection() -> None:
    async with engine.connect() as connection:
        result = await connection.execute(
            text(
                """
                SELECT
                    current_database(),
                    current_user,
                    version();
                """
            )
        )

        row = result.one()

        print("Подключение к PostgreSQL успешно.")
        print(f"База данных: {row[0]}")
        print(f"Пользователь: {row[1]}")
        print(f"Версия: {row[2]}")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(check_database_connection())