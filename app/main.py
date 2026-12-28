import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.memory import SimpleEventIsolation

from app.core.config import settings
from app.db.database import engine
from app.core.production_bot_guard import guard_polling, _POLLING_PERMIT
from app.core.production_pilot import PilotBoundary, PublicBoundary
from app.integrations.telegram_inline_settings import enable_inline_search

from app.handlers.start import router as start_router
from app.handlers.registration import router as registration_router
from app.handlers.stock_subscriptions import router as stock_subscriptions_router
from app.handlers.client_ui import router as client_ui_router
from app.handlers.inline_search import router as inline_search_router
from app.handlers.supply_requests import router as supply_requests_router
from app.handlers.supply_requests_admin import router as supply_requests_admin_router
from app.handlers.admin.applications import router as admin_router
from app.handlers.admin.review import router as admin_review_router
from app.handlers.admin.revoke import router as revoke_router
from app.handlers.admin.rejection import router as rejection_router
from app.handlers.admin.new_counterparty import router as new_counterparty_router

async def main(*, production_permit=None, pilot_ids=None):

    guard_polling(engine.url, production_permit)
    if not settings.bot_token:
        raise RuntimeError(
            "BOT_TOKEN не указан в файле .env"
        )

    bot = Bot(token=settings.bot_token)

    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    if pilot_ids is not None:
        boundary = PilotBoundary(pilot_ids)
        dp.update.outer_middleware(boundary)
        bot.session.middleware(boundary.outgoing)
    elif production_permit is _POLLING_PERMIT:
        dp.update.outer_middleware(PublicBoundary())

    dp.include_router(admin_router)
    dp.include_router(admin_review_router)
    dp.include_router(revoke_router)
    dp.include_router(rejection_router)
    dp.include_router(new_counterparty_router)

    dp.include_router(start_router)
    dp.include_router(registration_router)
    dp.include_router(supply_requests_admin_router)
    dp.include_router(supply_requests_router)
    dp.include_router(client_ui_router)
    dp.include_router(inline_search_router)
    # Поддерживаем старые inline-кнопки sub:add / sub:del из прежних сообщений.
    dp.include_router(stock_subscriptions_router)

    try:
        # Pilot must not change global Telegram settings or command menu.
        if pilot_ids is None:
            try:
                await enable_inline_search(bot)
                print("[BOT] Живой поиск Telegram: inline-режим включён", flush=True)
            except TelegramAPIError as error:
                logging.warning("Не удалось включить живой поиск Telegram: %s", type(error).__name__)
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="Начало работы / регистрация"),
                    BotCommand(command="menu", description="Главное меню ЕЦЗ"),
                    BotCommand(command="find", description="Поиск по каталогу"),
                    BotCommand(command="subscriptions", description="Мои подписки"),
                    BotCommand(command="business", description="Подборка для вашего бизнеса"),
                    BotCommand(command="status", description="Статус регистрации"),
                    BotCommand(command="request", description="Заявка на следующую поставку"),
                    BotCommand(command="my_requests", description="Мои заявки"),
                    BotCommand(command="supply_requests", description="Заявки клиентов (сотрудникам)"),
                ])
            except TelegramAPIError as error:
                logging.warning("Не удалось установить меню команд Telegram: %s", type(error).__name__)
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
