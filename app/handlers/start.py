"""Единая точка входа: регистрация, ожидание проверки, рабочее меню."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.filters.command import CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardRemove

from app.db.database import async_session_factory
from app.repositories.client import get_client_by_telegram_id
from app.services.client_service import start_registration
from app.states.registration import RegistrationStates
from app.handlers.registration import name_keyboard
from app.ui.client import main_keyboard
from app.core.security import is_admin
from app.services.stock_subscription_service import parse_stock_id

router = Router()


def _awaiting_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Проверить статус", callback_data="registration:status")],
    ])


def _status_text(client) -> str:
    status = client.registration_status
    if status == "awaiting_verification":
        parts = ["⏳ Ваша анкета уже получена.\n\nРегистрация ожидает проверки сотрудником."]
        if getattr(client, "id", None):
            parts.append(f"Номер заявки: {client.id}")
        if getattr(client, "organization_name", None):
            parts.append(f"Организация: {client.organization_name}")
        parts.append("\nКогда сотрудник примет решение, бот сообщит вам.\n"
                     "Проверить статус можно кнопкой ниже или командой /start.")
        return "\n".join(parts)
    if status == "active":
        return (
            "👋 С возвращением в ЕЦЗ!\n\n"
            "Ваша регистрация подтверждена.\n\n"
            "Здесь можно найти товар, открыть подборку для вашего бизнеса, проверить наличие по двум складам, "
            "подписаться на поступление, оставить заявку на следующую поставку "
            "и перейти в приложение для заказа.\n\n"
            "Выберите действие на клавиатуре ниже 👇"
        )
    if status == "rejected":
        return (
            "❌ Ваша регистрация не была подтверждена.\n\n"
            "Для уточнения причины или повторного обращения свяжитесь с сотрудником ЕЦЗ."
        )
    return (
        "Добро пожаловать в Единый центр закупок!\n\n"
        "Для начала работы необходимо пройти регистрацию.\n\n"
        "Шаг 1 из 4.\nУкажите ваше имя и фамилию:"
    )


@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext, command: CommandObject | None = None) -> None:
    user = message.from_user
    if user is None:
        return
    chat = getattr(message, "chat", None)
    if chat is not None and getattr(chat, "type", "private") != "private":
        await message.answer("Для регистрации и просмотра статуса откройте личный чат с ботом ЕЦЗ.")
        return
    async with async_session_factory() as session:
        async with session.begin():
            client = await start_registration(session=session, telegram_id=user.id)
            status = client.registration_status
    await state.clear()
    markup = None
    if status == "pending":
        await state.set_state(RegistrationStates.full_name)
        markup = name_keyboard
    elif status == "active":
        markup = main_keyboard(is_admin(user.id))
    elif status == "awaiting_verification":
        markup = _awaiting_keyboard()
    elif status == "rejected":
        markup = ReplyKeyboardRemove()
    if status == "active" and command and command.args and command.args.startswith("item_"):
        try:
            item_id = parse_stock_id(command.args[5:])
        except ValueError:
            pass
        else:
            from app.handlers.client_ui import render_item_card
            from app.services.product_card_service import load_product_card
            from app.ui.product_card import send_product_card
            try:
                card = await load_product_card(user.id, item_id, detailed_stock=True)
            except ValueError:
                pass
            else:
                text, buttons = render_item_card(card, from_alert=True)
                await send_product_card(message.bot, user.id, text, buttons, card.image, item_id=item_id)
                return
    await message.answer(_status_text(client), reply_markup=markup)


@router.message(Command("status"))
async def command_status(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if user is None:
        return
    chat = getattr(message, "chat", None)
    if chat is not None and getattr(chat, "type", "private") != "private":
        await message.answer("Для регистрации и просмотра статуса откройте личный чат с ботом ЕЦЗ.")
        return
    async with async_session_factory() as session:
        client = await get_client_by_telegram_id(session, user.id)
    if client is None:
        await message.answer("Вы ещё не регистрировались. Отправьте /start.")
        return
    if client.registration_status == "pending":
        await message.answer("Анкета ещё не отправлена. Чтобы заполнить её, отправьте /start.")
    elif client.registration_status == "active":
        await state.clear()
        await message.answer(_status_text(client), reply_markup=main_keyboard(is_admin(user.id)))
    elif client.registration_status == "awaiting_verification":
        await message.answer(_status_text(client), reply_markup=_awaiting_keyboard())
    else:
        await message.answer(_status_text(client))


@router.message(Command("media_id"))
async def media_channel_id(message: Message) -> None:
    """Администратор узнаёт ID приватного канала по пересланной записи."""
    if not message.from_user or not is_admin(message.from_user.id):
        return
    origin = getattr(getattr(message, "reply_to_message", None), "forward_origin", None)
    chat = getattr(origin, "chat", None)
    if getattr(chat, "type", None) == "channel" and str(chat.id).startswith("-100"):
        await message.answer(f"TELEGRAM_MEDIA_CHAT_ID={chat.id}")
    else:
        await message.answer("Перешлите запись из приватного канала сюда и ответьте на неё командой /media_id.")


@router.callback_query(F.data == "registration:status")
async def check_registration_status(callback: CallbackQuery, state: FSMContext) -> None:
    chat = getattr(callback.message, "chat", None)
    if chat is not None and getattr(chat, "type", "private") != "private":
        await callback.answer("Откройте личный чат с ботом ЕЦЗ", show_alert=True)
        return
    async with async_session_factory() as session:
        client = await get_client_by_telegram_id(session, callback.from_user.id)
    if client is None:
        await callback.answer("Отправьте /start для регистрации", show_alert=True)
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if client.registration_status == "active":
        await state.clear()
        await callback.message.answer(_status_text(client), reply_markup=main_keyboard(is_admin(callback.from_user.id)))
    elif client.registration_status == "awaiting_verification":
        await callback.message.answer(_status_text(client), reply_markup=_awaiting_keyboard())
    elif client.registration_status == "rejected":
        await callback.message.answer(_status_text(client))
    else:
        await callback.message.answer("Анкета не отправлена. Начните регистрацию командой /start.")
