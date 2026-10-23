
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    Message,
    CallbackQuery,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from app.states.registration import RegistrationStates

from app.db.database import async_session_factory
from app.services.client_service import submit_registration


router = Router()

phone_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(
                text="📱 Поделиться номером телефона",
                request_contact=True,
            )
        ]
    ],
    resize_keyboard=True,
    one_time_keyboard=True,
)

BUSINESS_TYPES = {
    "restaurant": "Ресторан",
    "cafe": "Кафе",
    "coffee_shop": "Кофейня",
    "fastfood": "Фастфуд",
    "confectionery": "Кондитерская",
    "bakery": "Пекарня",
    "grocery": "Продуктовый магазин",
    "production": "Пищевое производство",
    "other": "Другое",
}

business_type_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text=title,
                callback_data=f"business_type:{key}",
            )
        ]
        for key, title in BUSINESS_TYPES.items()
    ]
)

confirmation_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [
            InlineKeyboardButton(
                text="✅ Подтвердить анкету",
                callback_data="registration:confirm",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 Заполнить заново",
                callback_data="registration:restart",
            )
        ],
    ]
)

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
        "Для продолжения регистрации "
        "поделитесь вашим номером телефона, "
        "нажав кнопку ниже.",
        reply_markup=phone_keyboard,
    )


@router.message(RegistrationStates.full_name)
async def invalid_full_name(message: Message):
    await message.answer(
        "Отправьте имя и фамилию обычным текстовым сообщением."
    )

@router.message(RegistrationStates.phone, F.contact)
async def process_phone(
    message: Message,
    state: FSMContext,
):
    contact = message.contact
    user = message.from_user

    if contact is None or user is None:
        return

    # Проверяем, что контакт относится
    # к текущему Telegram-пользователю.
    if contact.user_id != user.id:
        await message.answer(
            "Пожалуйста, отправьте именно свой "
            "номер телефона через кнопку ниже."
        )
        return

    # Убираем пробелы, скобки и дефисы.
    digits = "".join(
        char for char in contact.phone_number
        if char in "0123456789"
    )

    if not 7 <= len(digits) <= 15:
        await message.answer(
            "Некорректный формат номера телефона. "
            "Попробуйте отправить контакт повторно."
        )
        return

    # Сохраняем международный префикс, если он есть.
    phone = (
        "+" + digits
        if contact.phone_number.startswith("+")
        else digits
    )

    await state.update_data(phone=phone)

    await state.set_state(
        RegistrationStates.business_type
    )

    await message.answer(
        "Номер телефона успешно получен!",
        reply_markup=ReplyKeyboardRemove(),
    )

    await message.answer(
        "Шаг 3 из 4.\n\n"
        "Выберите основной вид деятельности "
        "вашего бизнеса:",
        reply_markup=business_type_keyboard,
    )


@router.message(RegistrationStates.phone)
async def invalid_phone(message: Message):
    await message.answer(
        "Для продолжения регистрации "
        "нажмите кнопку «Поделиться номером телефона»."
    )


@router.callback_query(
    RegistrationStates.business_type,
    F.data.startswith("business_type:"),
)
async def process_business_type(
    callback: CallbackQuery,
    state: FSMContext,
):
    # Получаем внутренний идентификатор категории.
    key = callback.data.split(":", 1)[1]

    # Проверяем, существует ли такая категория.
    if key not in BUSINESS_TYPES:
        await callback.answer(
            "Неизвестный вид деятельности.",
            show_alert=True,
        )
        return

    business_type = BUSINESS_TYPES[key]

    # Сохраняем выбор во временной анкете.
    await state.update_data(
        business_type=business_type
    )

    # Переходим к следующему шагу.
    await state.set_state(
        RegistrationStates.organization_name
    )

    # Подтверждаем обработку нажатия.
    await callback.answer()

    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(
            reply_markup=None
        )

        await callback.message.answer(
            f"Вы выбрали: {business_type}\n\n"
            "Шаг 4 из 4.\n"
            "Укажите название вашей организации "
            "или торговой точки."
        )


@router.message(RegistrationStates.business_type)
async def invalid_business_type(message: Message):
    await message.answer(
        "Пожалуйста, выберите вид деятельности "
        "с помощью кнопок ниже.",
        reply_markup=business_type_keyboard,
    )

@router.message(
    RegistrationStates.organization_name,
    F.text,
)
async def process_organization_name(
    message: Message,
    state: FSMContext,
):
    organization_name = " ".join(
        message.text.split()
    )

    if (
        organization_name.startswith("/")
        or not organization_name
        or len(organization_name) > 200
    ):
        await message.answer(
            "Укажите корректное название организации "
            "или торговой точки (до 200 символов)."
        )
        return

    await state.update_data(
        organization_name=organization_name
    )

    # Получаем все ранее собранные данные.
    data = await state.get_data()

    await state.set_state(
        RegistrationStates.confirmation
    )

    text = (
        "📋 Проверьте данные регистрации:\n\n"
        f"👤 Имя: {data['full_name']}\n"
        f"📱 Телефон: {data['phone']}\n"
        f"🏪 Вид деятельности: {data['business_type']}\n"
        f"🏢 Организация: {data['organization_name']}\n\n"
        "Если всё верно, подтвердите анкету."
    )

    await message.answer(
        text,
        reply_markup=confirmation_keyboard,
    )


@router.message(RegistrationStates.organization_name)
async def invalid_organization_name(message: Message):
    await message.answer(
        "Пожалуйста, отправьте название вашей "
        "организации обычным текстовым сообщением."
    )



@router.callback_query(
    RegistrationStates.confirmation,
    F.data == "registration:confirm",
)
async def confirm_registration(
    callback: CallbackQuery,
    state: FSMContext,
):
    user = callback.from_user

    if not isinstance(callback.message, Message):
        await callback.answer(
            "Не удалось обработать сообщение.",
            show_alert=True,
        )
        return

    # Получаем анкету из FSM.
    data = await state.get_data()

    required_fields = (
        "full_name",
        "phone",
        "business_type",
        "organization_name",
    )

    if any(not data.get(field) for field in required_fields):
        await callback.answer(
            "Анкета заполнена не полностью. "
            "Начните регистрацию заново командой /start.",
            show_alert=True,
        )
        return

    try:
        async with async_session_factory() as session:
            async with session.begin():

                client = await submit_registration(
                    session=session,
                    telegram_id=user.id,
                    full_name=data["full_name"],
                    phone=data["phone"],
                    business_type=data["business_type"],
                    organization_name=data["organization_name"],
                )

                client_id = client.id

    except ValueError as error:
        await callback.answer(
            str(error),
            show_alert=True,
        )
        return

    # Сюда попадаем только после
    # успешного завершения транзакции.

    await state.clear()

    await callback.answer()

    await callback.message.edit_reply_markup(
        reply_markup=None
    )

    await callback.message.answer(
        "✅ Ваша анкета успешно сохранена!\n\n"
        f"Номер регистрации: {client_id}\n\n"
        "Данные переданы на этап проверки.\n"
        "После подтверждения регистрации "
        "вам станут доступны функции бота."
    )


@router.callback_query(
    RegistrationStates.confirmation,
    F.data == "registration:restart",
)
async def restart_registration(
    callback: CallbackQuery,
    state: FSMContext,
):
    await state.clear()

    await state.set_state(
        RegistrationStates.full_name
    )

    await callback.answer()

    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(
            reply_markup=None
        )

        await callback.message.answer(
            "🔄 Начнём заполнение анкеты заново.\n\n"
            "Шаг 1 из 4.\n"
            "Укажите ваше имя и фамилию:"
        )

@router.message(RegistrationStates.confirmation)
async def invalid_confirmation(message: Message):
    await message.answer(
        "Пожалуйста, подтвердите анкету "
        "или выберите «Заполнить заново»."
    )