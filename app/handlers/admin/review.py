
from uuid import UUID

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

import httpx

from app.integrations.moysklad.client import get_counterparty
from app.services.registration_review_service import (
    VERIFICATION_METHODS,
    approve_registration,
)
from app.core.security import is_admin
from app.db.database import async_session_factory
from app.repositories.client import get_client_by_id
from app.services.registration_review_service import (
    VERIFICATION_METHODS,
)
from app.states.admin_review import AdminReviewStates

from app.services.registration_notification_service import (
    notify_registration_result,
)

router = Router()


def verification_keyboard() -> InlineKeyboardMarkup:
    buttons = []

    for key, title in VERIFICATION_METHODS.items():
        buttons.append([
            InlineKeyboardButton(
                text=title,
                callback_data=f"ar:method:{key}",
            )
        ])

    return InlineKeyboardMarkup(
        inline_keyboard=buttons
    )

def review_preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➡️ Перейти к подтверждению",
                    callback_data="ar:approve:prepare",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отменить проверку",
                    callback_data="ar:review:cancel",
                )
            ],
        ]
    )


def final_approval_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подтвердить регистрацию",
                    callback_data="ar:approve:execute",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ Отменить",
                    callback_data="ar:review:cancel",
                )
            ],
        ]
    )

@router.callback_query(
    F.data.startswith("ar:start:")
)
async def start_admin_review(
    callback: CallbackQuery,
    state: FSMContext,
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
        await callback.answer(
            "Действие доступно только в личном чате.",
            show_alert=True,
        )
        return

    # Извлекаем ID клиента и UUID контрагента.
    try:
        parts = (callback.data or "").split(":")

        if len(parts) != 4:
            raise ValueError

        client_id = int(parts[2])
        counterparty_id = str(UUID(parts[3]))

        if client_id <= 0:
            raise ValueError

    except ValueError:
        await callback.answer(
            "Некорректные данные кнопки.",
            show_alert=True,
        )
        return

    # Проверяем актуальность заявки.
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

    # Начинаем новый административный диалог.
    await state.clear()

    await state.update_data(
        client_id=client_id,
        counterparty_id=counterparty_id,
    )

    await state.set_state(
        AdminReviewStates.verification_method
    )

    await callback.answer()

    await callback.message.answer(
        f"🔐 Проверка заявки №{client_id}\n\n"
        "Выберите способ, которым вы подтвердили "
        "право клиента представлять организацию.\n\n"
        "Если проверка ещё не проводилась, "
        "не выбирайте способ подтверждения.",
        reply_markup=verification_keyboard(),
    )


@router.callback_query(
    AdminReviewStates.verification_method,
    F.data.startswith("ar:method:"),
)
async def process_verification_method(
    callback: CallbackQuery,
    state: FSMContext,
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
        await callback.answer(
            "Действие недоступно.",
            show_alert=True,
        )
        return

    method = (callback.data or "").removeprefix(
        "ar:method:"
    )

    if method not in VERIFICATION_METHODS:
        await callback.answer(
            "Неизвестный способ проверки.",
            show_alert=True,
        )
        return

    data = await state.get_data()

    if not data.get("client_id") or not data.get("counterparty_id"):
        await state.clear()
        await callback.answer(
            "Данные проверки потеряны. Начните заново.",
            show_alert=True,
        )
        return

    await state.update_data(
        verification_method=method
    )

    await state.set_state(
        AdminReviewStates.verification_comment
    )

    await callback.answer()

    await callback.message.edit_reply_markup(
        reply_markup=None
    )

    await callback.message.answer(
        "✅ Способ проверки выбран:\n"
        f"{VERIFICATION_METHODS[method]}\n\n"
        "Теперь укажите основание подтверждения.\n\n"
        "Например: кто подтвердил полномочия "
        "представителя и каким образом.\n\n"
        "Комментарий должен содержать "
        "от 10 до 1000 символов."
    )


@router.message(
    AdminReviewStates.verification_comment,
    F.text,
)
async def process_verification_comment(
    message: Message,
    state: FSMContext,
):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return

    comment = " ".join(message.text.split())

    if comment.startswith("/"):
        await message.answer(
            "Введите основание проверки обычным текстом."
        )
        return

    if not 10 <= len(comment) <= 1000:
        await message.answer(
            "Комментарий должен содержать "
            "от 10 до 1000 символов.\n\n"
            "Попробуйте ещё раз."
        )
        return

    data = await state.get_data()

    client_id = data.get("client_id")
    counterparty_id = data.get("counterparty_id")
    method = data.get("verification_method")

    if (
        not client_id
        or not counterparty_id
        or method not in VERIFICATION_METHODS
    ):
        await state.clear()

        await message.answer(
            "Данные проверки не найдены.\n"
            "Начните процедуру заново через /applications."
        )
        return

    # Проверяем актуальное состояние заявки.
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
            await state.clear()

            await message.answer(
                "Заявка уже обработана или недоступна."
            )
            return

        client_name = client.full_name
        organization_name = client.organization_name

    await state.update_data(
        verification_comment=comment
    )

    await state.set_state(
        AdminReviewStates.final_confirmation
    )

    text = (
        "📋 Предварительный просмотр решения\n\n"
        f"Заявка №{client_id}\n"
        f"Клиент: {client_name or 'Не указано'}\n"
        f"Организация: {organization_name or 'Не указано'}\n\n"
        f"Контрагент МойСклад:\n{counterparty_id}\n\n"
        "Способ проверки:\n"
        f"{VERIFICATION_METHODS[method]}\n\n"
        f"Основание:\n{comment}\n\n"
        "⚠️ Это предварительный просмотр.\n"
        "Регистрация ещё не подтверждена."
    )

    await message.answer(
        text,
        reply_markup=review_preview_keyboard(),
    )


@router.message(AdminReviewStates.verification_comment)
async def invalid_verification_comment(
    message: Message,
):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return

    await message.answer(
        "Пожалуйста, отправьте текстовое "
        "основание проверки."
    )


@router.callback_query(
    AdminReviewStates.final_confirmation,
    F.data == "ar:approve:prepare",
)
async def prepare_approval(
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

    data = await state.get_data()

    client_id = data.get("client_id")
    counterparty_id = data.get("counterparty_id")
    method = data.get("verification_method")
    comment = data.get("verification_comment")

    if (
        not isinstance(client_id, int)
        or client_id <= 0
        or not isinstance(counterparty_id, str)
        or method not in VERIFICATION_METHODS
        or not isinstance(comment, str)
        or not 10 <= len(comment.strip()) <= 1000
    ):
        await state.clear()
        await callback.answer(
            "Данные проверки неполные. Начните заново.",
            show_alert=True,
        )
        return

    async with async_session_factory() as session:
        client = await get_client_by_id(session, client_id)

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

        client_name = client.full_name
        organization_name = client.organization_name

    await callback.answer()

    try:
        counterparty = await get_counterparty(counterparty_id)
    except (httpx.HTTPError, ValueError, RuntimeError):
        await callback.message.answer(
            "Не удалось проверить контрагента в МойСклад."
        )
        return

    if counterparty["archived"]:
        await callback.message.answer(
            "Этот контрагент находится в архиве. "
            "Подтверждение запрещено."
        )
        return

    await state.update_data(
        approval_ready=True
    )

    text = (
        "⚠️ Окончательное подтверждение\n\n"
        f"Заявка №{client_id}\n"
        f"Клиент: {client_name}\n"
        f"Организация из анкеты: {organization_name}\n\n"
        "Контрагент МойСклад:\n"
        f"{counterparty['name']}\n"
        f"UUID: {counterparty_id}\n\n"
        "Способ проверки:\n"
        f"{VERIFICATION_METHODS[method]}\n\n"
        f"Основание:\n{comment}\n\n"
        "Подтверждайте регистрацию только если "
        "полномочия клиента действительно проверены.\n\n"
        "После подтверждения клиент получит "
        "статус active."
    )

    await callback.message.edit_text(
        text,
        reply_markup=final_approval_keyboard(),
    )


@router.callback_query(
    AdminReviewStates.final_confirmation,
    F.data == "ar:approve:execute",
)
async def execute_approval(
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

    data = await state.get_data()

    if data.get("approval_ready") is not True:
        await callback.answer(
            "Сначала пройдите окончательную проверку.",
            show_alert=True,
        )
        return

    client_id = data.get("client_id")
    counterparty_id = data.get("counterparty_id")
    method = data.get("verification_method")
    comment = data.get("verification_comment")

    if (
        not isinstance(client_id, int)
        or client_id <= 0
        or not isinstance(counterparty_id, str)
        or method not in VERIFICATION_METHODS
        or not isinstance(comment, str)
        or not 10 <= len(comment.strip()) <= 1000
    ):
        await state.clear()
        await callback.answer(
            "Данные проверки недействительны.",
            show_alert=True,
        )
        return

    await callback.answer()

    try:
        async with async_session_factory() as session:
            async with session.begin():
                decision_id = await approve_registration(
                    session=session,
                    client_id=client_id,
                    admin_telegram_id=callback.from_user.id,
                    counterparty_id=counterparty_id,
                    verification_method=method,
                    comment=comment,
                )

    except (ValueError, PermissionError) as error:
        await callback.message.answer(
            f"Регистрация не подтверждена:\n{error}"
        )
        return

    except httpx.HTTPError:
        await callback.message.answer(
            "Не удалось проверить контрагента через API. "
            "Попробуйте позже."
        )
        return

    notification_sent = await notify_registration_result(
        bot=callback.bot,
        client_id=client_id,
        expected_status="active",
    )

    await state.clear()

    notification_text = (
        "✅ Уведомление отправлено клиенту."
        if notification_sent
        else "⚠️ Не удалось отправить уведомление клиенту."
    )

    await callback.message.edit_text(
        "✅ Регистрация подтверждена!\n\n"
        f"Клиент №{client_id}\n"
        "Новый статус: active\n"
        f"Контрагент: {counterparty_id}\n"
        f"Решение в журнале: №{decision_id}\n\n"
        f"{notification_text}"
    )


@router.callback_query(
    F.data == "ar:review:cancel",
)
async def cancel_admin_review(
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

    await state.clear()
    await callback.answer()

    await callback.message.edit_text(
        "❌ Административная проверка отменена.\n\n"
        "Статус клиента не изменён.\n"
        "Для возврата к заявкам используйте /applications."
    )
