
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.models.registration_decision import RegistrationDecision
from app.repositories.client import get_client_by_id
from app.services.registration_review_service import (
    revoke_registration_approval,
    revoke_registration_rejection,
)
from app.states.revocation import RevocationStates


router = Router()


def revocation_keyboard():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Подтвердить отмену",
                    callback_data="rev:execute",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ Отменить действие",
                    callback_data="rev:cancel",
                )
            ],
        ]
    )



@router.message(Command("revoke"))
async def start_revocation(
    message: Message,
    state: FSMContext,
):
    if message.chat.type != ChatType.PRIVATE:
        return

    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
    ):
        await message.answer("Доступ запрещён.")
        return

    parts = (message.text or "").split()

    if len(parts) != 3:
        await message.answer(
            "Формат команды:\n"
            "/revoke ID_клиента ID_решения"
        )
        return

    try:
        client_id = int(parts[1])
        decision_id = int(parts[2])

        if client_id <= 0 or decision_id <= 0:
            raise ValueError

    except ValueError:
        await message.answer(
            "Идентификаторы должны быть "
            "положительными целыми числами."
        )
        return

    # Получаем клиента и последнее решение.
    async with async_session_factory() as session:
        client = await get_client_by_id(
            session,
            client_id,
        )

        stmt = (
            select(RegistrationDecision)
            .where(
                RegistrationDecision.client_id == client_id
            )
            .order_by(
                RegistrationDecision.id.desc()
            )
            .limit(1)
        )

        last_decision = (
            await session.scalars(stmt)
        ).one_or_none()

        if client is None or last_decision is None:
            await message.answer(
                "Клиент или административное "
                "решение не найдены."
            )
            return

        if last_decision.id != decision_id:
            await message.answer(
                "Отменить можно только последнее "
                "административное решение."
            )
            return

        decision_type = last_decision.decision

        if decision_type == "approved":
            valid = (
                client.registration_status == "active"
                and client.moysklad_id
                == last_decision.moysklad_id
            )
            action = "подтверждения"

        elif decision_type == "rejected":
            valid = (
                client.registration_status == "rejected"
            )
            action = "отклонения"

        else:
            await message.answer(
                "Это решение нельзя отменить "
                "через команду /revoke."
            )
            return

        if not valid:
            await message.answer(
                "Текущее состояние клиента "
                "не соответствует решению."
            )
            return

    await state.clear()

    await state.update_data(
        client_id=client_id,
        original_decision_id=decision_id,
        decision_type=decision_type,
    )

    await state.set_state(
        RevocationStates.reason
    )

    await message.answer(
        f"🔄 Отмена {action}\n\n"
        f"Клиент №{client_id}\n"
        f"Исходное решение №{decision_id}\n\n"
        "Укажите причину отмены "
        "(от 10 до 1000 символов).\n\n"
        "Пока данные клиента не изменены."
    )



@router.message(
    RevocationStates.reason,
    F.text,
)
async def process_revocation_reason(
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
            "Укажите причину обычным текстом "
            "длиной от 10 до 1000 символов."
        )
        return

    await state.update_data(reason=reason)
    await state.set_state(
        RevocationStates.confirmation
    )

    data = await state.get_data()

    await message.answer(
        "⚠️ Подтверждение отмены регистрации\n\n"
        f"Клиент №{data['client_id']}\n"
        f"Исходное решение №{data['original_decision_id']}\n\n"
        f"Причина:\n{reason}\n\n"
        "После подтверждения:\n"
        "• статус станет awaiting_verification;\n"
        "• связь с МойСклад будет очищена;\n"
        "• история решений сохранится.\n\n"
        "Продолжить?",
        reply_markup=revocation_keyboard(),
    )



@router.callback_query(
    RevocationStates.confirmation,
    F.data == "rev:execute",
)
async def execute_revocation(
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
    decision_id = data.get("original_decision_id")
    decision_type = data.get("decision_type")
    reason = data.get("reason")

    if (
        not isinstance(client_id, int)
        or not isinstance(decision_id, int)
        or decision_type not in ("approved", "rejected")
        or not isinstance(reason, str)
        or not 10 <= len(reason.strip()) <= 1000
    ):
        await state.clear()
        await callback.answer(
            "Некорректные данные проверки.",
            show_alert=True,
        )
        return

    # Выбираем нужную бизнес-операцию.
    if decision_type == "approved":
        revoke_func = revoke_registration_approval
    else:
        revoke_func = revoke_registration_rejection

    await callback.answer()

    try:
        async with async_session_factory() as session:
            async with session.begin():

                new_decision_id = await revoke_func(
                    session=session,
                    client_id=client_id,
                    original_decision_id=decision_id,
                    admin_telegram_id=callback.from_user.id,
                    reason=reason,
                )

    except (ValueError, PermissionError) as error:
        await state.clear()

        await callback.message.answer(
            f"Отмена не выполнена:\n{error}"
        )
        return

    await state.clear()

    await callback.message.edit_text(
        "✅ Административное решение отменено.\n\n"
        f"Клиент №{client_id}\n"
        f"Отменённое решение №{decision_id}\n\n"
        "Новый статус: awaiting_verification\n"
        "Привязка к МойСклад очищена.\n\n"
        f"Новое решение в журнале: №{new_decision_id}"
    )



@router.callback_query(
    F.data == "rev:cancel",
)
async def cancel_revocation(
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

    if await state.get_state() != (
        RevocationStates.confirmation.state
    ):
        await callback.answer(
            "Процедура уже неактуальна.",
            show_alert=True,
        )
        return

    await state.clear()
    await callback.answer()

    await callback.message.edit_text(
        "Отмена подтверждения прервана.\n"
        "Данные клиента не изменены."
    )
