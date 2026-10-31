
import logging

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.repositories.client import get_client_by_id
from app.services.registration_review_service import (
    reject_registration,
)
from app.states.admin_review import AdminReviewStates

from app.services.registration_notification_service import (
    notify_registration_result,
)


router = Router()
logger = logging.getLogger(__name__)


def rejection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ Окончательно отклонить",
                    callback_data="ar:reject:execute",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Отменить действие",
                    callback_data="ar:reject:cancel",
                )
            ],
        ]
    )


def cancel_rejection_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⬅️ Отменить отклонение",
                    callback_data="ar:reject:cancel",
                )
            ]
        ]
    )


@router.callback_query(
    F.data.startswith("ar:reject:start:")
)
async def start_rejection(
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
            or client.registration_status
            != "awaiting_verification"
        ):
            await callback.answer(
                "Заявка недоступна для отклонения.",
                show_alert=True,
            )
            return

        client_name = client.full_name

    await state.clear()

    await state.update_data(client_id=client_id)

    await state.set_state(
        AdminReviewStates.rejection_reason
    )

    await callback.answer()

    await callback.message.answer(
        f"❌ Отклонение заявки №{client_id}\n\n"
        f"Клиент: {client_name or 'Не указано'}\n\n"
        "Укажите причину отказа.\n"
        "От 10 до 1000 символов.\n\n"
        "Пока статус клиента не изменяется.",
        reply_markup=cancel_rejection_keyboard(),
    )


@router.message(
    AdminReviewStates.rejection_reason,
    F.text,
)
async def process_rejection_reason(
    message: Message,
    state: FSMContext,
):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return

    reason = " ".join(message.text.split())

    if (
        reason.startswith("/")
        or not 10 <= len(reason) <= 1000
    ):
        await message.answer(
            "Введите корректную причину отказа "
            "длиной от 10 до 1000 символов."
        )
        return

    data = await state.get_data()
    client_id = data.get("client_id")

    if not isinstance(client_id, int):
        await state.clear()
        await message.answer(
            "Данные заявки потеряны. Начните заново."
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

        client_name = client.full_name
        organization_name = client.organization_name

    await state.update_data(reason=reason)

    await state.set_state(
        AdminReviewStates.rejection_confirmation
    )

    await message.answer(
        "⚠️ Подтверждение отклонения\n\n"
        f"Заявка №{client_id}\n"
        f"Клиент: {client_name or 'Не указано'}\n"
        f"Организация: {organization_name or 'Не указано'}\n\n"
        f"Причина:\n{reason}\n\n"
        "После подтверждения статус клиента "
        "изменится на rejected.\n\n"
        "Вы уверены?",
        reply_markup=rejection_keyboard(),
    )


@router.callback_query(
    AdminReviewStates.rejection_confirmation,
    F.data == "ar:reject:execute",
)
async def execute_rejection(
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
    reason = data.get("reason")

    if (
        not isinstance(client_id, int)
        or client_id <= 0
        or not isinstance(reason, str)
        or not 10 <= len(reason.strip()) <= 1000
    ):
        await state.clear()
        await callback.answer(
            "Некорректные данные решения.",
            show_alert=True,
        )
        return

    await callback.answer()

    try:
        async with async_session_factory() as session:
            async with session.begin():
                decision_id = await reject_registration(
                    session=session,
                    client_id=client_id,
                    admin_telegram_id=callback.from_user.id,
                    reason=reason,
                )


    except (ValueError, PermissionError) as error:
        await state.clear()

        await callback.message.answer(

            f"Отклонение не выполнено:\n{error}"

        )
        return

    # Решение уже зафиксировано транзакцией PostgreSQL.
    # Очищаем FSM ДО уведомления, чтобы исключение Telegram API
    # не оставило администратору возможность повторно нажать «отклонить».
    await state.clear()

    try:
        notification_sent = await notify_registration_result(
            bot=callback.bot,
            client_id=client_id,
            expected_status="rejected",
        )
    except Exception:
        logger.exception(
            "Не удалось отправить уведомление об отказе клиенту №%s",
            client_id,
        )
        notification_sent = False

    # Готовим результат отправки уведомления.

    if notification_sent:
        notification_text = (
            "✅ Уведомление отправлено клиенту."
        )

    else:
        notification_text = (
            "⚠️ Не удалось отправить уведомление клиенту."
        )

    # Показываем администратору результат.
    await callback.message.edit_text(
        "❌ Регистрация отклонена.\n\n"
        f"Клиент №{client_id}\n"
        "Статус: rejected\n"
        f"Решение в журнале: №{decision_id}\n\n"
        "Причина отказа сохранена.\n\n"
        f"{notification_text}"
    )

@router.callback_query(
    F.data == "ar:reject:cancel",
)
async def cancel_rejection(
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
        AdminReviewStates.rejection_reason.state,
        AdminReviewStates.rejection_confirmation.state,
    ):
        await callback.answer(
            "Процедура уже неактуальна.",
            show_alert=True,
        )
        return

    await state.clear()
    await callback.answer()

    await callback.message.edit_text(
        "✅ Отклонение отменено.\n\n"
        "Статус клиента остался без изменений.\n"
        "Вернуться к заявкам: /applications"
    )
