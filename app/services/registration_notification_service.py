
import logging
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

from app.db.database import async_session_factory
from app.repositories.client import get_client_by_id
from app.ui.client import main_keyboard


logger = logging.getLogger(__name__)

RegistrationResult = Literal["active", "rejected"]


async def notify_registration_result(
    bot: Bot,
    client_id: int,
    expected_status: RegistrationResult,
) -> bool:
    """
    Отправляет клиенту уведомление о результате регистрации.

    True  — сообщение отправлено через Telegram API.
    False — уведомление не удалось отправить.
    """

    async with async_session_factory() as session:
        client = await get_client_by_id(
            session=session,
            client_id=client_id,
        )

        if client is None:
            logger.warning(
                "Клиент %s не найден для уведомления",
                client_id,
            )
            return False

        # Защита от отправки устаревшего уведомления.
        if client.registration_status != expected_status:
            logger.warning(
                "У клиента %s изменился статус: %s",
                client_id,
                client.registration_status,
            )
            return False

        telegram_id = client.telegram_id

    if expected_status == "active":
        text = (
            "✅ Ваша регистрация подтверждена!\n\n"
            "Ваша организация прошла проверку.\n"
            "Теперь вы можете пользоваться доступными "
            "функциями Telegram-бота ЕЦЗ.\n\n"
            "Для оформления заказов используйте "
            "мобильное приложение Единого центра "
            "закупок для бизнеса.\n\n"
            "Главное меню теперь доступно на клавиатуре ниже.\n"
            "Также можно отправить /start."
        )

    else:
        text = (
            "❌ Ваша заявка на регистрацию отклонена.\n\n"
            "Для уточнения причины и повторной подачи "
            "заявки обратитесь к сотруднику "
            "Единого центра закупок для бизнеса.\n\n"
            "Если вы считаете, что произошла ошибка, "
            "свяжитесь с администрацией."
        )

    try:
        await bot.send_message(
            chat_id=telegram_id,
            text=text,
            reply_markup=main_keyboard() if expected_status == "active" else None,
        )

    except (TelegramAPIError, OSError) as error:
        logger.warning(
            "Не удалось уведомить клиента %s: %s",
            client_id,
            error,
        )
        return False

    logger.info(
        "Клиент %s уведомлён о статусе %s",
        client_id,
        expected_status,
    )

    return True
