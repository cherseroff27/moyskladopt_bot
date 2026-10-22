from aiogram.fsm.context import FSMContext
from app.states.registration import RegistrationStates

from aiogram import Router
from aiogram.filters import CommandStart
from aiogram.types import Message

from app.db.database import async_session_factory
from app.services.client_service import start_registration


router = Router()


@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext):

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
        await state.clear()
        await state.set_state(RegistrationStates.full_name)

        text = (
            "Добро пожаловать в Единый центр закупок!\n\n"
            "Для начала работы необходимо пройти регистрацию.\n\n"
            "Шаг 1 из 4.\n"
            "Укажите ваше имя и фамилию:"
        )

    elif status == "awaiting_verification":
        await state.clear()

        text = (
            "Ваша анкета уже получена.\n\n"
            "Регистрация ожидает проверки сотрудником."
        )

    elif status == "active":
        await state.clear()

        text = (
            "С возвращением!\n\n"
            "Ваша регистрация подтверждена."
        )

    elif status == "rejected":
        await state.clear()

        text = (
            "Ваша регистрация не была подтверждена.\n"
            "Для уточнения информации обратитесь "
            "к сотруднику компании."
        )

    else:
        text = "Неизвестный статус регистрации."

    await message.answer(text)
