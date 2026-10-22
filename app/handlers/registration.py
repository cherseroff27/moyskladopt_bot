
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message

from app.states.registration import RegistrationStates


router = Router()


@router.message(RegistrationStates.full_name, F.text)
async def process_full_name(
    message: Message,
    state: FSMContext,
):
    full_name = message.text.strip()

    if full_name.startswith("/"):
        await message.answer(
            "Пожалуйста, укажите имя и фамилию."
        )
        return

    if not full_name or len(full_name) > 150:
        await message.answer(
            "Некорректное имя.\n"
            "Введите имя и фамилию (до 150 символов)."
        )
        return

    await state.update_data(full_name=full_name)

    await state.set_state(RegistrationStates.phone)

    await message.answer(
        f"Приятно познакомиться, {full_name}!\n\n"
        "Шаг 2 из 4.\n"
        "Теперь укажите ваш контактный номер телефона."
    )


@router.message(RegistrationStates.full_name)
async def invalid_full_name(message: Message):
    await message.answer(
        "Отправьте имя и фамилию обычным текстовым сообщением."
    )
