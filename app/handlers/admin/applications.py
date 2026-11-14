import httpx
from uuid import UUID

from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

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
from app.ui.formatting import format_msk
from app.repositories.client import (
    get_client_by_id,
    get_pending_applications,
)

from app.integrations.moysklad.client import (
    search_counterparties,
    get_counterparty,
    find_possible_counterparties,
)


router = Router()

class NewCounterpartyStates(StatesGroup):
    entering_name = State()
    preview_name = State()
    duplicate_confirmation = State()
    duplicate_reason = State()
    creation_method = State()
    creation_comment = State()
    creation_confirmation = State()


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
                    text="🔍 Проверить возможные дубликаты",
                    callback_data=f"admin:ms_duplicates:{client_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отклонить регистрацию",
                    callback_data=f"ar:reject:start:{client_id}",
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
        f"{format_msk(client.created_at)}\n\n"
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
        # Убираем внешние кавычки анкеты: «КофеТочка» и КофеТочка
        # должны давать одинаковый поисковый запрос.
        counterparties = await search_counterparties(
            query=organization_name.strip(' "\'«»“”'),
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
                    text="✅ Проверить и привязать",
                    callback_data=(
                        f"ar:start:{client_id}:{counterparty_id}"
                    ),
                )
            ],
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


@router.callback_query(
    F.data.startswith("admin:ms_duplicates:")
)
async def show_possible_duplicates(
    callback: CallbackQuery,
):
    # 1. Проверяем административные права.
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer()
        return

    # 2. Определяем заявку.
    try:
        client_id = int(
            (callback.data or "").rsplit(":", 1)[1]
        )

        if client_id <= 0:
            raise ValueError

    except (ValueError, IndexError):
        await callback.answer(
            "Некорректный номер заявки.",
            show_alert=True,
        )
        return

    # 3. Загружаем заявку из PostgreSQL.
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
                "Заявка уже обработана или недоступна.",
                show_alert=True,
            )
            return

        organization_name = (
            client.organization_name or ""
        ).strip()

    if not organization_name:
        await callback.answer(
            "Название организации не указано.",
            show_alert=True,
        )
        return

    await callback.answer()

    # 4. Выполняем расширенный поиск.
    try:
        matches = await find_possible_counterparties(
            organization_name
        )

    except httpx.HTTPStatusError as error:
        await callback.message.answer(
            "Ошибка поиска в МойСклад.\n"
            f"HTTP: {error.response.status_code}"
        )
        return

    except httpx.RequestError:
        await callback.message.answer(
            "Не удалось подключиться к МойСклад."
        )
        return

    except (ValueError, RuntimeError):
        await callback.message.answer(
            "Не удалось выполнить проверку совпадений."
        )
        return

    # 5. Показываем ограниченное число результатов.
    visible_matches = matches[:8]

    lines = [
        f"🔍 Проверка дубликатов — заявка №{client_id}",
        "",
        f"Организация: {clean_text(organization_name)}",
        "",
        f"Найдено возможных совпадений: {len(matches)}",
        "",
    ]

    if not matches:
        lines.append(
            "Возможные совпадения не найдены."
        )
    else:
        for number, item in enumerate(
            visible_matches,
            start=1,
        ):
            lines.append(
                f"{number}. {clean_text(item['name'], 100)}"
            )

        if len(matches) > len(visible_matches):
            lines.append(
                f"\nПоказаны первые {len(visible_matches)} "
                "совпадений."
            )

    lines.extend([
        "",
        "⚠️ Результаты поиска требуют проверки.",
        "Отсутствие совпадений не гарантирует, "
        "что организация отсутствует в МойСклад.",
        "",
        "Новые контрагенты пока не создаются.",
    ])

    # 6. Добавляем кнопки для просмотра карточек.

    # Кнопки найденных контрагентов.
    buttons = []

    for item in visible_matches:
        buttons.append([
            InlineKeyboardButton(
                text=(
                    "🏢 " + clean_text(item["name"], 40)
                ),
                callback_data=(
                    f"admin:ms_view:{client_id}:{item['id']}"
                ),
            )
        ])

    # Одна общая кнопка подготовки новой карточки.
    buttons.append([
        InlineKeyboardButton(
            text="➕ Подготовить нового контрагента",
            callback_data=f"admin:ms_create_prepare:{client_id}",
        )
    ])

    # Кнопка возврата.
    buttons.append([
        InlineKeyboardButton(
            text="⬅️ Вернуться к заявке",
            callback_data=f"admin:application:{client_id}",
        )
    ])

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=buttons
    )

    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=keyboard,
    )

@router.callback_query(
    F.data.startswith("admin:ms_create_prepare:")
)
async def prepare_new_counterparty(
    callback: CallbackQuery,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer()
        return

    try:
        client_id = int(
            (callback.data or "").rsplit(":", 1)[1]
        )

        if client_id <= 0:
            raise ValueError

    except (ValueError, IndexError):
        await callback.answer(
            "Некорректный ID заявки.",
            show_alert=True,
        )
        return

    async with async_session_factory() as session:
        client = await get_client_by_id(
            session,
            client_id,
        )

        if (
            client is None
            or client.registration_status != "awaiting_verification"
        ):
            await callback.answer(
                "Заявка уже обработана или недоступна.",
                show_alert=True,
            )
            return

        organization_name = clean_text(
            client.organization_name,
            150,
        )
        full_name = clean_text(client.full_name)
        phone = clean_text(client.phone, 30)
        business_type = clean_text(client.business_type)

    await callback.answer()

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Указать название контрагента",
                    callback_data=f"nc:name:start:{client_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Вернуться к проверке дубликатов",
                    callback_data=f"admin:ms_duplicates:{client_id}",
                )
            ],
        ]
    )

    await callback.message.edit_text(
        f"➕ Подготовка нового контрагента\n\n"
        f"Заявка №{client_id}\n\n"
        f"Организация: {organization_name}\n"
        f"Представитель: {full_name}\n"
        f"Телефон: {phone}\n"
        f"Вид деятельности: {business_type}\n\n"
        "⚠️ Перед созданием необходимо:\n"
        "• Проверить возможные дубликаты.\n"
        "• Подтвердить сведения об организации.\n"
        "• Проверить полномочия заявителя.\n"
        "• Подтвердить создание карточки.\n\n"
        "Сейчас это предварительный просмотр.\n"
        "Данные в МойСклад не изменяются.",
        reply_markup=keyboard,
    )

@router.callback_query(
    F.data.startswith("nc:name:start:")
)
async def start_counterparty_name_input(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer()
        return

    try:
        client_id = int(
            (callback.data or "").rsplit(":", 1)[1]
        )

        if client_id <= 0:
            raise ValueError

    except (ValueError, IndexError):
        await callback.answer(
            "Некорректная заявка.",
            show_alert=True,
        )
        return

    async with async_session_factory() as session:
        client = await get_client_by_id(
            session,
            client_id,
        )

        if (
            client is None
            or client.registration_status
            != "awaiting_verification"
        ):
            await callback.answer(
                "Заявка уже обработана.",
                show_alert=True,
            )
            return

    await state.clear()

    await state.update_data(
        client_id=client_id,
    )

    await state.set_state(
        NewCounterpartyStates.entering_name
    )

    await callback.answer()

    await callback.message.answer(
        f"✏️ Название нового контрагента\n\n"
        f"Заявка №{client_id}\n\n"
        "Введите название, под которым "
        "организация должна отображаться "
        "в МойСклад.\n\n"
        "От 3 до 150 символов.\n\n"
        "⚠️ Это пока только подготовка. "
        "Новая карточка не создаётся.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="❌ Отменить ввод",
                        callback_data="nc:name:cancel",
                    )
                ]
            ]
        ),
    )


@router.message(
    NewCounterpartyStates.entering_name,
    F.text,
)
async def process_counterparty_name(
    message: Message,
    state: FSMContext,
):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return

    name = " ".join(message.text.split())

    if not 3 <= len(name) <= 150 or name.startswith("/"):
        await message.answer(
            "Название должно содержать "
            "от 3 до 150 символов.\n"
            "Введите корректное название."
        )
        return

    data = await state.get_data()
    client_id = data.get("client_id")

    if not isinstance(client_id, int) or client_id <= 0:
        await state.clear()
        await message.answer(
            "Данные заявки потеряны. "
            "Начните подготовку заново."
        )
        return

    async with async_session_factory() as session:
        client = await get_client_by_id(
            session,
            client_id,
        )

        if (
            client is None
            or client.registration_status
            != "awaiting_verification"
        ):
            await state.clear()
            await message.answer(
                "Заявка уже обработана или недоступна."
            )
            return

        original_name = client.organization_name

    await state.update_data(
        counterparty_name=name,
        checked_name=None,
        checked_matches=None,
        checked_candidate_names=[],
        duplicate_override_name=None,
        duplicate_override_matches=None,
        duplicate_override_reason=None,
        duplicate_review_acknowledged=False,
    )

    await state.set_state(
        NewCounterpartyStates.preview_name
    )

    await message.answer(
        "📋 Предварительный просмотр\n\n"
        f"Заявка №{client_id}\n\n"
        "Название из анкеты:\n"
        f"{clean_text(original_name, 150)}\n\n"
        "Название для МойСклад:\n"
        f"{name}\n\n"
        "⚠️ Название ещё не проверено "
        "на дублирование.\n"
        "Контрагент не создан.\n"
        "Данные в PostgreSQL не изменены.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🔎 Проверить новое название на дубликаты",
                        callback_data="nc:name:check",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="✏️ Изменить название",
                        callback_data=f"nc:name:start:{client_id}",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="❌ Завершить подготовку",
                        callback_data="nc:name:cancel",
                    )
                ],
            ]
        ),
    )


@router.callback_query(
    F.data == "nc:name:cancel"
)
async def cancel_counterparty_name_input(
    callback: CallbackQuery,
    state: FSMContext,
):
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer()
        return

    current_state = await state.get_state()

    if current_state not in (
            NewCounterpartyStates.entering_name.state,
            NewCounterpartyStates.preview_name.state,
            NewCounterpartyStates.duplicate_confirmation.state,
            NewCounterpartyStates.duplicate_reason.state,
            NewCounterpartyStates.creation_method.state,
            NewCounterpartyStates.creation_comment.state,
            NewCounterpartyStates.creation_confirmation.state,
    ):
        await callback.answer(
            "Подготовка уже неактуальна.",
            show_alert=True,
        )
        return

    data = await state.get_data()
    client_id = data.get("client_id")

    await state.clear()
    await callback.answer()

    buttons = []

    if isinstance(client_id, int) and client_id > 0:
        buttons.append([
            InlineKeyboardButton(
                text="📋 Вернуться к заявке",
                callback_data=f"admin:application:{client_id}",
            )
        ])

    await callback.message.edit_text(
        "❌ Подготовка контрагента завершена.\n\n"
        "Новая карточка в МойСклад не создавалась.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=buttons
        ) if buttons else None,
    )

@router.callback_query(
    NewCounterpartyStates.preview_name,
    F.data == "nc:name:check",
)
async def check_new_counterparty_name(
    callback: CallbackQuery,
    state: FSMContext,
):
    # Проверяем администратора и тип чата.
    if not is_admin(callback.from_user.id):
        await callback.answer(
            "Доступ запрещён.",
            show_alert=True,
        )
        return

    if (
        not isinstance(callback.message, Message)
        or callback.message.chat.type != ChatType.PRIVATE
    ):
        await callback.answer()
        return

    # Получаем данные из FSM.
    data = await state.get_data()

    client_id = data.get("client_id")
    name = data.get("counterparty_name")

    if (
        not isinstance(client_id, int)
        or client_id <= 0
        or not isinstance(name, str)
        or not 3 <= len(name) <= 150
    ):
        await state.clear()
        await callback.answer(
            "Данные подготовки недействительны.",
            show_alert=True,
        )
        return

    # Убеждаемся, что заявку ещё можно обработать.
    async with async_session_factory() as session:
        client = await get_client_by_id(
            session,
            client_id,
        )

        if (
            client is None
            or client.registration_status != "awaiting_verification"
        ):
            await state.clear()
            await callback.answer(
                "Заявка уже обработана или недоступна.",
                show_alert=True,
            )
            return

        # Название из анкеты проверяем отдельно: введённое администратором
        # длинное название не должно скрывать совпадение по исходному имени.
        original_name = (client.organization_name or "").strip()

    await callback.answer()

    # Перед поиском сбрасываем старый результат проверки.
    await state.update_data(
        checked_name=None,
        checked_matches=None,
        checked_candidate_names=[],
        duplicate_override_name=None,
        duplicate_override_matches=None,
        duplicate_override_reason=None,
        duplicate_review_acknowledged=False,
    )

    # Ищем совпадения по новому названию И названию из анкеты.
    # Это два независимых критерия поиска, результаты объединяются по UUID.
    try:
        matches = await find_possible_counterparties(name)
        original_search_name = original_name.strip(' "\'«»“”')
        if (original_search_name and
                original_search_name.casefold() != name.casefold()):
            original_matches = await find_possible_counterparties(
                original_search_name
            )
            by_id = {item["id"]: item for item in matches}
            for item in original_matches:
                by_id[item["id"]] = item
            matches = list(by_id.values())

    except httpx.HTTPStatusError as error:
        status = error.response.status_code

        print(
            f"[МОЙСКЛАД] Ошибка HTTP: {status}"
        )
        print(
            "[МОЙСКЛАД] Ответ API:",
            error.response.text[:500],
        )

        await callback.message.answer(
            "Не удалось проверить название через МойСклад.\n"
            f"HTTP-статус: {status}"
        )
        return

    except httpx.RequestError as error:
        print(
            "[МОЙСКЛАД] Ошибка соединения:",
            type(error).__name__,
            str(error),
        )

        await callback.message.answer(
            "Не удалось подключиться к МойСклад.\n"
            "Подробности записаны в терминал."
        )
        return

    except (ValueError, RuntimeError) as error:
        print(
            "[МОЙСКЛАД] Ошибка проверки:",
            type(error).__name__,
            str(error),
        )

        await callback.message.answer(
            "Не удалось выполнить проверку названия."
        )
        return

    # Поиск завершился успешно: сохраняем название и число совпадений.
    await state.update_data(
        checked_name=name,
        checked_matches=len(matches),
        checked_candidate_names=[
            clean_text(item["name"], 100) for item in matches[:8]
        ],
    )

    # Формируем результат.
    lines = [
        "🔎 Проверка нового названия",
        "",
        f"Заявка №{client_id}",
        f"Название для создания: {name}",
        f"Название из анкеты: {clean_text(original_name, 150)}",
        "",
        f"Найдено возможных совпадений: {len(matches)}",
        "",
    ]

    if matches:
        for number, item in enumerate(matches[:8], start=1):
            lines.append(
                f"{number}. {clean_text(item['name'], 100)}"
            )

        if len(matches) > 8:
            lines.append(
                "\nПоказаны первые 8 совпадений."
            )
    else:
        lines.append(
            "По текущим поисковым запросам "
            "совпадения не обнаружены."
        )

    lines.extend([
        "",
        "⚠️ Поиск показывает возможные совпадения, "
        "но не доказывает тождество организаций.",
        "",
        "Контрагент ещё не создан.",
    ])

    # Формируем кнопки результата проверки.
    rows = []

    # Совпадения не являются автоматическим запретом.
    # Для них потребуется отдельное подтверждение администратора.
    if not matches:
        rows.append([
            InlineKeyboardButton(
                text="✅ Продолжить создание",
                callback_data="nc:create:begin",
            )
        ])
    else:
        rows.append([
            InlineKeyboardButton(
                text="⚠️ Создать отдельного контрагента",
                callback_data="nc:create:duplicates",
            )
        ])

    # Эти две кнопки показываем всегда.
    rows.extend([
        [
            InlineKeyboardButton(
                text="✏️ Изменить название",
                callback_data=f"nc:name:start:{client_id}",
            )
        ],
        [
            InlineKeyboardButton(
                text="❌ Завершить подготовку",
                callback_data="nc:name:cancel",
            )
        ],
    ])

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=rows
    )

    await callback.message.edit_text(
        "\n".join(lines),
        reply_markup=keyboard,
    )
