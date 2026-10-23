import httpx
from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.repositories.client import (
    get_client_by_id,
    get_pending_applications,
)

from app.integrations.moysklad.client import (
    search_counterparties,
    get_counterparty,
)


router = Router()


def clean_text(
    value: str | None,
    max_length: int = 80,
) -> str:
    if not value:
        return "Не указано"

    return " ".join(value.split())[:max_length]


def applications_keyboard(applications):
    buttons = []

    for client in applications:
        name = clean_text(client.full_name, 35)

        buttons.append([
            InlineKeyboardButton(
                text=f"№{client.id} — {name}",
                callback_data=f"admin:application:{client.id}",
            )
        ])

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )



def application_detail_keyboard(client_id: int):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔎 Найти в МойСклад",
                    callback_data=f"admin:ms_search:{client_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К списку заявок",
                    callback_data="admin:applications:list",
                )
            ],
        ]
    )


async def load_applications_text_and_keyboard():
    async with async_session_factory() as session:
        applications = await get_pending_applications(
            session=session,
            limit=10,
        )

    if not applications:
        return (
            "Сейчас нет заявок, ожидающих проверки.",
            None,
        )

    text = (
        "📋 Заявки на регистрацию\n\n"
        "Выберите клиента для просмотра анкеты.\n"
        f"Показано заявок: {len(applications)} "
        "(не более 10)."
    )

    return text, applications_keyboard(applications)


@router.message(Command("applications"))
async def show_applications(message: Message):

    if message.chat.type != ChatType.PRIVATE:
        return

    user = message.from_user

    if user is None or not is_admin(user.id):
        await message.answer(
            "У вас нет доступа к этой команде."
        )
        return

    text, keyboard = (
        await load_applications_text_and_keyboard()
    )

    await message.answer(
        text,
        reply_markup=keyboard,
    )


@router.callback_query(
    F.data == "admin:applications:list"
)
async def back_to_applications(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer()
        return

    text, keyboard = (
        await load_applications_text_and_keyboard()
    )

    await callback.answer()

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
    )


@router.callback_query(
    F.data.startswith("admin:application:")
)
async def show_application_detail(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer()
        return

    try:
        client_id = int(
            callback.data.rsplit(":", 1)[1]
        )
    except (ValueError, IndexError, AttributeError):
        await callback.answer(
            "Некорректный идентификатор заявки.",
            show_alert=True,
        )
        return

    async with async_session_factory() as session:
        client = await get_client_by_id(
            session=session,
            client_id=client_id,
        )

    if (
        client is None
        or client.registration_status
        != "awaiting_verification"
    ):
        await callback.answer(
            "Заявка не найдена или её статус изменился.",
            show_alert=True,
        )
        return

    text = (
        f"📄 Заявка №{client.id}\n\n"
        f"👤 Имя: {clean_text(client.full_name)}\n"
        f"📱 Телефон: {clean_text(client.phone, 30)}\n"
        f"🏪 Деятельность: "
        f"{clean_text(client.business_type)}\n"
        f"🏢 Организация: "
        f"{clean_text(client.organization_name)}\n\n"
        f"Telegram ID: {client.telegram_id}\n"
        f"Дата создания: "
        f"{client.created_at:%d.%m.%Y %H:%M} UTC\n\n"
        "Статус: Ожидает проверки"
    )

    await callback.answer()

    await callback.message.edit_text(
        text,
        reply_markup=application_detail_keyboard(client.id),
    )

@router.callback_query(
    F.data.startswith("admin:ms_search:")
)
async def search_moysklad_for_application(
    callback: CallbackQuery,
):
    # Проверяем права администратора.
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer()
        return

    # Получаем ID регистрационной заявки.
    try:
        client_id = int(
            callback.data.rsplit(":", 1)[1]
        )
    except (ValueError, IndexError, AttributeError):
        await callback.answer(
            "Некорректный ID заявки.",
            show_alert=True,
        )
        return

    # Загружаем заявку из PostgreSQL.
    async with async_session_factory() as session:
        client = await get_client_by_id(
            session=session,
            client_id=client_id,
        )

        if (
            client is None
            or client.registration_status
            != "awaiting_verification"
        ):
            await callback.answer(
                "Заявка не найдена или её статус изменился.",
                show_alert=True,
            )
            return

        organization_name = (
            client.organization_name or ""
        ).strip()

    if not organization_name:
        await callback.answer(
            "В заявке отсутствует название организации.",
            show_alert=True,
        )
        return

    # Отвечаем Telegram на нажатие кнопки,
    # чтобы убрать индикатор загрузки.
    await callback.answer()

    # Ищем контрагентов через API МойСклад.
    try:
        counterparties = await search_counterparties(
            query=organization_name,
            limit=10,
        )

    except httpx.HTTPStatusError as error:
        await callback.message.answer(
            "Не удалось выполнить поиск в МойСклад.\n"
            f"HTTP-статус: {error.response.status_code}"
        )
        return

    except httpx.RequestError:
        await callback.message.answer(
            "Ошибка подключения к МойСклад.\n"
            "Проверьте соединение и попробуйте позже."
        )
        return

    except (ValueError, RuntimeError):
        await callback.message.answer(
            "Поиск не выполнен. "
            "Проверьте настройки интеграции."
        )
        return

    # Формируем ответ администратора.
    if not counterparties:
        text = (
            f"🔎 Поиск для заявки №{client_id}\n\n"
            f"Организация: {clean_text(organization_name)}\n\n"
            "Совпадений в МойСклад не найдено."
        )

    else:
        lines = [
            f"🔎 Результаты поиска для заявки №{client_id}",
            "",
            f"Запрос: {clean_text(organization_name)}",
            "",
            f"Найдено: {len(counterparties)}",
            "",
        ]

        for number, counterparty in enumerate(
            counterparties,
            start=1,
        ):
            lines.extend([
                f"{number}. {clean_text(counterparty['name'], 150)}",
                f"ID: {counterparty['id']}",
                "",
            ])

        lines.append(
            "Совпадение названия не подтверждает "
            "принадлежность клиента к организации."
        )

        text = "\n".join(lines)

    keyboard_rows = []

    # Для каждого найденного контрагента
    # создаём отдельную кнопку.
    for counterparty in counterparties:
        keyboard_rows.append([
            InlineKeyboardButton(
                text=(
                        "🔎 "
                        + clean_text(counterparty["name"], 45)
                ),
                callback_data=(
                    f"admin:ms_view:{client_id}:"
                    f"{counterparty['id']}"
                ),
            )
        ])

    keyboard_rows.append([
        InlineKeyboardButton(
            text="⬅️ Вернуться к заявке",
            callback_data=f"admin:application:{client_id}",
        )
    ])

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=keyboard_rows
    )

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
    )

@router.callback_query(
    F.data.startswith("admin:ms_view:")
)
async def show_moysklad_counterparty(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if not isinstance(callback.message, Message):
        await callback.answer()
        return

    if callback.message.chat.type != ChatType.PRIVATE:
        await callback.answer()
        return

    # Разбираем данные кнопки.
    try:
        parts = callback.data.split(":")

        if len(parts) != 4:
            raise ValueError

        client_id = int(parts[2])
        counterparty_id = str(UUID(parts[3]))

    except (ValueError, AttributeError):
        await callback.answer(
            "Некорректные данные кнопки.",
            show_alert=True,
        )
        return

    # Проверяем актуальность заявки.
    async with async_session_factory() as session:
        client = await get_client_by_id(
            session=session,
            client_id=client_id,
        )

        if (
            client is None
            or client.registration_status
            != "awaiting_verification"
        ):
            await callback.answer(
                "Заявка уже недоступна.",
                show_alert=True,
            )
            return

    await callback.answer()

    # Получаем подробности из МойСклад.
    try:
        counterparty = await get_counterparty(
            counterparty_id
        )

    except httpx.HTTPStatusError as error:
        await callback.message.answer(
            "Не удалось получить контрагента.\n"
            f"HTTP-статус: {error.response.status_code}"
        )
        return

    except httpx.RequestError:
        await callback.message.answer(
            "Не удалось подключиться к МойСклад."
        )
        return

    except (ValueError, RuntimeError):
        await callback.message.answer(
            "Ошибка получения данных контрагента."
        )
        return

    text = (
        "🏢 Карточка контрагента МойСклад\n\n"
        f"Название: {clean_text(counterparty['name'], 150)}\n"
        f"Юридическое наименование: "
        f"{clean_text(counterparty['legal_title'], 150)}\n"
        f"ИНН: {clean_text(counterparty['inn'], 20)}\n"
        f"Телефон: {clean_text(counterparty['phone'], 50)}\n"
        f"Email: {clean_text(counterparty['email'], 100)}\n"
        f"Архивный: {'Да' if counterparty['archived'] else 'Нет'}\n\n"
        f"UUID: {counterparty['id']}\n\n"
        "⚠️ Контрагент пока не привязан к заявке.\n"
        "Необходимо подтвердить полномочия клиента."
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⬅️ К результатам поиска",
                    callback_data=f"admin:ms_search:{client_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📋 К заявке",
                    callback_data=f"admin:application:{client_id}",
                )
            ],
        ]
    )

    await callback.message.edit_text(
        text,
        reply_markup=keyboard,
    )