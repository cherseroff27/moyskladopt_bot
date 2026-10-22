
from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message

from app.db.database import async_session_factory
from app.services.client_service import start_registration


router = Router()


@router.message(CommandStart())
async def command_start(message: Message):

    user = message.from_user

    if user is None:
        return

    async with async_session_factory() as session:
        async with session.begin():

            client = await start_registration(
                session=session,
                telegram_id=user.id,
            )

            status = client.registration_status

    if status == "pending":
        text = (
            "Добро пожаловать в Единый центр закупок!\n\n"
            "Для начала работы необходимо "
            "пройти регистрацию.\n\n"
            "Анкета регистрации скоро будет доступна."
        )

    elif status == "awaiting_verification":
        text = (
            "Ваша анкета уже получена.\n\n"
            "Регистрация ожидает проверки сотрудником."
        )

    elif status == "active":
        text = (
            "С возвращением!\n\n"
            "Ваша регистрация подтверждена."
        )

    elif status == "rejected":
        text = (
            "Ваша регистрация не была подтверждена.\n"
            "Для уточнения информации обратитесь "
            "к сотруднику компании."
        )

    else:
        text = "Неизвестный статус регистрации."

    await message.answer(text)
