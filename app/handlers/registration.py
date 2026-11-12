"""Пошаговая регистрация с возвратом, отменой и редактированием полей.

Данные до подтверждения живут только в FSM. При отмене PostgreSQL не меняется.
Существующий сервис submit_registration остаётся единственной точкой записи анкеты.
"""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    KeyboardButton, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove,
)

from app.db.database import async_session_factory
from app.services.client_service import submit_registration
from app.states.registration import RegistrationStates

router = Router()
BACK = "⬅️ Назад"
CANCEL = "❌ Отмена регистрации"
EDIT_FIELD = "registration_edit_field"

BUSINESS_TYPES = {
    "restaurant": "Ресторан", "cafe": "Кафе", "coffee_shop": "Кофейня",
    "fastfood": "Фастфуд", "confectionery": "Кондитерская", "bakery": "Пекарня",
    "grocery": "Продуктовый магазин", "production": "Пищевое производство",
    "other": "Другое",
}


def _reply_nav(*, back: bool) -> ReplyKeyboardMarkup:
    buttons = [KeyboardButton(text=BACK)] if back else []
    return ReplyKeyboardMarkup(
        keyboard=[buttons] + [[KeyboardButton(text=CANCEL)]],
        resize_keyboard=True, one_time_keyboard=False,
        input_field_placeholder="Введите ответ или выберите действие",
    )


name_keyboard = _reply_nav(back=False)
organization_keyboard = _reply_nav(back=True)
phone_keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📱 Поделиться номером телефона", request_contact=True)],
        [KeyboardButton(text=BACK), KeyboardButton(text=CANCEL)],
    ], resize_keyboard=True, one_time_keyboard=False,
)

business_type_keyboard = InlineKeyboardMarkup(
    inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data=f"business_type:{key}")]
        for key, title in BUSINESS_TYPES.items()
    ] + [
        [InlineKeyboardButton(text=BACK, callback_data="registration:back")],
        [InlineKeyboardButton(text=CANCEL, callback_data="registration:cancel")],
    ],
)

confirmation_keyboard = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="✅ Подтвердить анкету", callback_data="registration:confirm")],
    [InlineKeyboardButton(text="✏️ Изменить ФИО", callback_data="registration:edit:full_name"),
     InlineKeyboardButton(text="✏️ Телефон", callback_data="registration:edit:phone")],
    [InlineKeyboardButton(text="✏️ Вид деятельности", callback_data="registration:edit:business_type")],
    [InlineKeyboardButton(text="✏️ Организацию", callback_data="registration:edit:organization_name")],
    [InlineKeyboardButton(text=BACK, callback_data="registration:back")],
    [InlineKeyboardButton(text="🔄 Заполнить заново", callback_data="registration:restart")],
    [InlineKeyboardButton(text=CANCEL, callback_data="registration:cancel")],
])


def _summary(data: dict) -> str:
    """Простой текст: содержимое пользовательской анкеты не интерпретируется как HTML."""
    return (
        "📋 Проверьте данные регистрации:\n\n"
        f"👤 Имя: {data['full_name']}\n"
        f"📱 Телефон: {data['phone']}\n"
        f"🏪 Вид деятельности: {data['business_type']}\n"
        f"🏢 Организация: {data['organization_name']}\n\n"
        "Если всё верно, подтвердите анкету. Любое поле можно исправить отдельно."
    )


async def _ask_step(message: Message, field: str, *, editing: bool = False) -> None:
    if field == "full_name":
        await message.answer(
            ("✏️ Изменение ФИО. Укажите новое имя и фамилию:" if editing else
             "Шаг 1 из 4.\nУкажите ваше имя и фамилию:"),
            reply_markup=name_keyboard if not editing else organization_keyboard,
        )
    elif field == "phone":
        await message.answer(
            ("✏️ Изменение телефона. Отправьте свой контакт кнопкой ниже:" if editing else
             "Шаг 2 из 4.\nПоделитесь номером телефона кнопкой ниже:"),
            reply_markup=phone_keyboard,
        )
    elif field == "business_type":
        # Старую reply-клавиатуру скрываем, потому что выбор делается inline.
        await message.answer("Выберите вид деятельности:", reply_markup=ReplyKeyboardRemove())
        await message.answer(
            ("✏️ Изменение вида деятельности:" if editing else
             "Шаг 3 из 4.\nВыберите основной вид деятельности:"),
            reply_markup=business_type_keyboard,
        )
    elif field == "organization_name":
        await message.answer(
            ("✏️ Изменение организации. Укажите новое название:" if editing else
             "Шаг 4 из 4.\nУкажите название организации или торговой точки:"),
            reply_markup=organization_keyboard,
        )
    else:
        raise ValueError("Неизвестный этап регистрации")


async def _show_confirmation(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if not all(data.get(key) for key in ("full_name", "phone", "business_type", "organization_name")):
        # Не отправляем частично заполненную анкету на запись.
        await state.set_state(RegistrationStates.full_name)
        await _ask_step(message, "full_name")
        return
    if data.get(EDIT_FIELD):
        await state.update_data(**{EDIT_FIELD: None})
    await state.set_state(RegistrationStates.confirmation)
    # Удаляем клавиатуру шагов, иначе «Назад/Отмена» останутся под анкетой.
    await message.answer("✅ Данные собраны. Проверьте анкету ниже.", reply_markup=ReplyKeyboardRemove())
    await message.answer(_summary(data), reply_markup=confirmation_keyboard)


@router.message(RegistrationStates.full_name, F.text == CANCEL)
@router.message(RegistrationStates.phone, F.text == CANCEL)
@router.message(RegistrationStates.business_type, F.text == CANCEL)
@router.message(RegistrationStates.organization_name, F.text == CANCEL)
@router.message(RegistrationStates.confirmation, F.text == CANCEL)
async def cancel_registration_text(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Регистрация отменена. Данные незавершённой анкеты не сохранены.\n"
        "Чтобы начать снова, отправьте /start.",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.callback_query(F.data == "registration:cancel")
async def cancel_registration_callback(callback: CallbackQuery, state: FSMContext) -> None:
    current = await state.get_state()
    if not current or not str(current).startswith("RegistrationStates:"):
        await callback.answer("Эта анкета уже неактуальна", show_alert=True)
        return
    await state.clear()
    await callback.answer("Регистрация отменена")
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            "Регистрация отменена. Чтобы начать заново, отправьте /start.",
            reply_markup=ReplyKeyboardRemove(),
        )


@router.message(RegistrationStates.full_name, F.text == BACK)
@router.message(RegistrationStates.phone, F.text == BACK)
@router.message(RegistrationStates.business_type, F.text == BACK)
@router.message(RegistrationStates.organization_name, F.text == BACK)
@router.message(RegistrationStates.confirmation, F.text == BACK)
async def back_registration_text(message: Message, state: FSMContext) -> None:
    await _go_back(message, state)


async def _go_back(message: Message, state: FSMContext) -> None:
    current = await state.get_state()
    data = await state.get_data()
    # При исправлении поля «Назад» ведёт к анкете без сохранения нового значения.
    if data.get(EDIT_FIELD):
        await _show_confirmation(message, state)
        return
    previous = {
        RegistrationStates.phone.state: (RegistrationStates.full_name, "full_name"),
        RegistrationStates.business_type.state: (RegistrationStates.phone, "phone"),
        RegistrationStates.organization_name.state: (RegistrationStates.business_type, "business_type"),
        RegistrationStates.confirmation.state: (RegistrationStates.organization_name, "organization_name"),
    }.get(current)
    if previous:
        await state.set_state(previous[0])
        await _ask_step(message, previous[1])
    else:
        await message.answer("Вы на первом шаге. Можно отменить регистрацию.", reply_markup=name_keyboard)


@router.callback_query(RegistrationStates.business_type, F.data == "registration:back")
@router.callback_query(RegistrationStates.confirmation, F.data == "registration:back")
async def back_registration_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        await _go_back(callback.message, state)


@router.callback_query(RegistrationStates.confirmation, F.data.startswith("registration:edit:"))
async def edit_registration_field(callback: CallbackQuery, state: FSMContext) -> None:
    field = callback.data.rsplit(":", 1)[-1]
    states = {
        "full_name": RegistrationStates.full_name,
        "phone": RegistrationStates.phone,
        "business_type": RegistrationStates.business_type,
        "organization_name": RegistrationStates.organization_name,
    }
    if field not in states:
        await callback.answer("Неизвестное поле", show_alert=True)
        return
    await state.update_data(**{EDIT_FIELD: field})
    await state.set_state(states[field])
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        await _ask_step(callback.message, field, editing=True)


@router.message(RegistrationStates.full_name, F.text)
async def process_full_name(message: Message, state: FSMContext) -> None:
    full_name = " ".join(message.text.split())
    if full_name.startswith("/") or not full_name or len(full_name) > 150:
        await message.answer("Введите корректные имя и фамилию (до 150 символов).")
        return
    data = await state.get_data()
    await state.update_data(full_name=full_name)
    if data.get(EDIT_FIELD) == "full_name":
        await _show_confirmation(message, state)
    else:
        await state.set_state(RegistrationStates.phone)
        await message.answer(
            f"Приятно познакомиться, {full_name}!\n\n"
            "Шаг 2 из 4.\nДля продолжения поделитесь своим номером телефона кнопкой ниже.",
            reply_markup=phone_keyboard,
        )


@router.message(RegistrationStates.full_name)
async def invalid_full_name(message: Message) -> None:
    await message.answer("Отправьте имя и фамилию обычным текстовым сообщением.")


@router.message(RegistrationStates.phone, F.contact)
async def process_phone(message: Message, state: FSMContext) -> None:
    contact = message.contact
    user = message.from_user
    if contact is None or user is None:
        return
    if contact.user_id != user.id:
        await message.answer("Пожалуйста, отправьте именно свой номер телефона через кнопку ниже.")
        return
    digits = "".join(ch for ch in contact.phone_number if ch in "0123456789")
    if not 7 <= len(digits) <= 15:
        await message.answer("Некорректный номер телефона. Отправьте контакт повторно.")
        return
    phone = "+" + digits if contact.phone_number.startswith("+") else digits
    data = await state.get_data()
    await state.update_data(phone=phone)
    if data.get(EDIT_FIELD) == "phone":
        await _show_confirmation(message, state)
    else:
        await state.set_state(RegistrationStates.business_type)
        await message.answer("Номер телефона успешно получен!", reply_markup=ReplyKeyboardRemove())
        await message.answer(
            "Шаг 3 из 4.\n\nВыберите основной вид деятельности вашего бизнеса:",
            reply_markup=business_type_keyboard,
        )


@router.message(RegistrationStates.phone)
async def invalid_phone(message: Message) -> None:
    await message.answer("Нажмите «Поделиться номером телефона» либо «Назад» или «Отмена».", reply_markup=phone_keyboard)


@router.callback_query(RegistrationStates.business_type, F.data.startswith("business_type:"))
async def process_business_type(callback: CallbackQuery, state: FSMContext) -> None:
    key = callback.data.split(":", 1)[1]
    if key not in BUSINESS_TYPES:
        await callback.answer("Неизвестный вид деятельности.", show_alert=True)
        return
    label = BUSINESS_TYPES[key]
    data = await state.get_data()
    await state.update_data(business_type=label)
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        if data.get(EDIT_FIELD) == "business_type":
            await _show_confirmation(callback.message, state)
        else:
            await state.set_state(RegistrationStates.organization_name)
            await callback.message.answer(
                f"Вы выбрали: {label}\n\n"
                "Шаг 4 из 4.\nУкажите название вашей организации или торговой точки.",
                reply_markup=organization_keyboard,
            )


@router.message(RegistrationStates.business_type)
async def invalid_business_type(message: Message) -> None:
    await message.answer("Выберите вид деятельности с помощью кнопок:", reply_markup=business_type_keyboard)


@router.message(RegistrationStates.organization_name, F.text)
async def process_organization_name(message: Message, state: FSMContext) -> None:
    org = " ".join(message.text.split())
    if org.startswith("/") or not org or len(org) > 200:
        await message.answer("Укажите название организации или торговой точки (до 200 символов).")
        return
    await state.update_data(organization_name=org)
    await _show_confirmation(message, state)


@router.message(RegistrationStates.organization_name)
async def invalid_organization_name(message: Message) -> None:
    await message.answer("Отправьте название организации текстом либо нажмите «Назад».")


@router.callback_query(RegistrationStates.confirmation, F.data == "registration:confirm")
async def confirm_registration(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    if not isinstance(callback.message, Message):
        await callback.answer("Не удалось обработать сообщение.", show_alert=True)
        return
    data = await state.get_data()
    required = ("full_name", "phone", "business_type", "organization_name")
    if any(not data.get(field) for field in required):
        await callback.answer("Анкета заполнена не полностью. Начните регистрацию заново командой /start.", show_alert=True)
        return
    try:
        async with async_session_factory() as session:
            async with session.begin():
                client = await submit_registration(
                    session=session, telegram_id=user.id,
                    full_name=data["full_name"], phone=data["phone"],
                    business_type=data["business_type"], organization_name=data["organization_name"],
                )
                client_id = client.id
    except ValueError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "✅ Ваша анкета успешно сохранена!\n\n"
        f"Номер регистрации: {client_id}\n\n"
        "Данные переданы на проверку сотруднику ЕЦЗ.\n"
        "После подтверждения откроются поиск, остатки и подписки.\n"
        "Проверить статус: /start",
        reply_markup=ReplyKeyboardRemove(),
    )


@router.callback_query(RegistrationStates.confirmation, F.data == "registration:restart")
async def restart_registration(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(RegistrationStates.full_name)
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            "🔄 Начнём заполнение анкеты заново.\n\nШаг 1 из 4.\nУкажите ваше имя и фамилию:",
            reply_markup=name_keyboard,
        )


@router.message(RegistrationStates.confirmation)
async def invalid_confirmation(message: Message) -> None:
    await message.answer("Подтвердите анкету или выберите поле для изменения кнопками под анкетой.", reply_markup=confirmation_keyboard)
