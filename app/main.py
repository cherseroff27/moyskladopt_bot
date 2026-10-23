import asyncio
import logging

from aiogram import Bot, Dispatcher

from app.core.config import settings
from app.db.database import engine

from app.handlers.start import router as start_router
from app.handlers.registration import router as registration_router
from app.handlers.admin.applications import router as admin_router


async def main():

    if not settings.bot_token:
        raise RuntimeError(
            "BOT_TOKEN не указан в файле .env"
        )

    bot = Bot(token=settings.bot_token)

    dp = Dispatcher()

    dp.include_router(admin_router)
    dp.include_router(start_router)
    dp.include_router(registration_router)

    try:
        await dp.start_polling(bot)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
