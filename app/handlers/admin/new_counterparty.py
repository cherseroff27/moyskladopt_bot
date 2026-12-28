"""Telegram-интерфейс создания нового контрагента для зарегистрированного администратора.

Подключается к Dispatcher после applications_router.
"""
import logging

import httpx
from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.handlers.admin.applications import NewCounterpartyStates
from app.integrations.moysklad.client import create_counterparty
from app.core.production_pilot import PilotWriteDenied
from app.services.new_counterparty_service import activate_created_counterparty
from app.services.registration_notification_service import notify_registration_result
from app.services.registration_review_service import (
    VERIFICATION_METHODS,
    ensure_not_self_approval,
    get_client_for_review,
)

router = Router()
logger = logging.getLogger(__name__)


def is_private_admin(callback: CallbackQuery) -> bool:
    return (
        is_admin(callback.from_user.id)
        and isinstance(callback.message, Message)
        and callback.message.chat.type == ChatType.PRIVATE
    )


def checked_name_is_current(data: dict) -> bool:
    """Поиск для текущего названия завершён успешно."""
    name = data.get("counterparty_name")
    matches = data.get("checked_matches")
    return (
        isinstance(name, str)
        and 3 <= len(name) <= 150
        and data.get("checked_name") == name
        and isinstance(matches, int)
        and not isinstance(matches, bool)
        and matches >= 0
        and isinstance(data.get("client_id"), int)
        and data["client_id"] > 0
    )


def duplicate_review_is_complete(data: dict) -> bool:
    """Для найденных совпадений нужно осознанное решение администратора."""
    if not checked_name_is_current(data):
        return False
    if data["checked_matches"] == 0:
        return True
    reason = data.get("duplicate_override_reason")
    return (
        data.get("duplicate_review_acknowledged") is True
        and data.get("duplicate_override_name") == data["counterparty_name"]
        and data.get("duplicate_override_matches") == data["checked_matches"]
        and isinstance(reason, str)
        and 20 <= len(reason) <= 300
    )


def build_audit_comment(data: dict, verification_comment: str) -> str:
    """Основание отдельной карточки попадает в журнал решений PostgreSQL."""
    if data["checked_matches"] == 0:
        return verification_comment
    return (
        f"{verification_comment}\n"
        f"Найдены возможные совпадения: {data['checked_matches']}. "
        f"Причина создания отдельного контрагента: "
        f"{data['duplicate_override_reason']}"
    )


async def ask_verification_method(message: Message, data: dict) -> None:
    buttons = [
        [InlineKeyboardButton(text=title, callback_data=f"nc:create:method:{key}")]
        for key, title in VERIFICATION_METHODS.items()
    ]
    buttons.append([
        InlineKeyboardButton(text="❌ Прервать", callback_data="nc:name:cancel")
    ])
    await message.answer(
        f"🔐 Создание нового контрагента\n\nЗаявка №{data['client_id']}\n"
        f"Название: {data['counterparty_name']}\n\n"
        "Укажите, как вы ФАКТИЧЕСКИ проверили полномочия заявителя.\n"
        "Если проверки не было — прервите процедуру.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.callback_query(
    NewCounterpartyStates.preview_name,
    F.data == "nc:create:duplicates",
)
async def begin_duplicate_review(callback: CallbackQuery, state: FSMContext):
    if not is_private_admin(callback):
        await callback.answer("Доступ запрещён", show_alert=True)
        return

    data = await state.get_data()
    if not checked_name_is_current(data) or data["checked_matches"] <= 0:
        await callback.answer(
            "Сначала выполните успешную проверку названия", show_alert=True
        )
        return

    try:
        async with async_session_factory() as session:
            client = await get_client_for_review(session, data["client_id"])
            ensure_not_self_approval(
                client_telegram_id=client.telegram_id,
                admin_telegram_id=callback.from_user.id,
            )
    except (ValueError, PermissionError) as exc:
        await state.clear()
        await callback.answer(str(exc), show_alert=True)
        return

    candidates = data.get("checked_candidate_names") or []
    if not isinstance(candidates, list):
        candidates = []
    lines = [
        "⚠️ Возможные дубликаты найдены", "",
        f"Заявка №{data['client_id']}",
        f"Новое название: {data['counterparty_name']}",
        f"Совпадений: {data['checked_matches']}", "",
    ]
    for index, candidate in enumerate(candidates[:8], start=1):
        lines.append(f"{index}. {candidate}")
    lines.extend([
        "", "Перед созданием проверьте найденные карточки.",
        "Продолжайте только для другой организации либо для "
        "контролируемого теста без доступа к существующей карточке.",
    ])
    await state.set_state(NewCounterpartyStates.duplicate_confirmation)
    await callback.answer()
    await callback.message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="✅ Подтвердить отдельное создание",
                callback_data="nc:create:duplicates:confirm",
            )],
            [InlineKeyboardButton(
                text="❌ Отменить подготовку", callback_data="nc:name:cancel",
            )],
        ]),
    )


@router.callback_query(
    NewCounterpartyStates.duplicate_confirmation,
    F.data == "nc:create:duplicates:confirm",
)
async def confirm_duplicate_review(callback: CallbackQuery, state: FSMContext):
    if not is_private_admin(callback):
        await callback.answer("Доступ запрещён", show_alert=True)
        return
    data = await state.get_data()
    if not checked_name_is_current(data) or data["checked_matches"] <= 0:
        await state.clear()
        await callback.answer("Проверка устарела", show_alert=True)
        return

    await state.update_data(duplicate_review_acknowledged=True)
    await state.set_state(NewCounterpartyStates.duplicate_reason)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "Укажите, почему требуется ОТДЕЛЬНАЯ карточка, несмотря на "
        "найденные совпадения (20–300 символов).\n"
        "Укажите факты, отличающие организации, либо явно обозначьте "
        "контролируемый тестовый сценарий."
    )


@router.message(NewCounterpartyStates.duplicate_reason, F.text)
async def receive_duplicate_reason(message: Message, state: FSMContext):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return
    reason = " ".join(message.text.split())
    if reason.startswith("/") or not 20 <= len(reason) <= 300:
        await message.answer("Введите причину отдельного создания: 20–300 символов.")
        return

    data = await state.get_data()
    if (
        not checked_name_is_current(data)
        or data["checked_matches"] <= 0
        or data.get("duplicate_review_acknowledged") is not True
    ):
        await state.clear()
        await message.answer("Проверка устарела. Начните заново через /applications.")
        return

    await state.update_data(
        duplicate_override_name=data["counterparty_name"],
        duplicate_override_matches=data["checked_matches"],
        duplicate_override_reason=reason,
    )
    await state.set_state(NewCounterpartyStates.creation_method)
    await ask_verification_method(message, data)


@router.callback_query(
    NewCounterpartyStates.preview_name,
    F.data == "nc:create:begin",
)
async def begin_creation(callback: CallbackQuery, state: FSMContext):
    if not is_private_admin(callback):
        await callback.answer("Доступ запрещён", show_alert=True)
        return

    data = await state.get_data()
    if not checked_name_is_current(data) or data["checked_matches"] != 0:
        await callback.answer(
            "Сначала проверьте актуальное название на дубликаты.",
            show_alert=True,
        )
        return

    if data["client_id"] <= 0:
        await callback.answer("Некорректная заявка", show_alert=True)
        return

    try:
        async with async_session_factory() as session:
            client = await get_client_for_review(session, data["client_id"])
            ensure_not_self_approval(
                client_telegram_id=client.telegram_id,
                admin_telegram_id=callback.from_user.id,
            )
    except (ValueError, PermissionError) as exc:
        await state.clear()
        await callback.answer(str(exc), show_alert=True)
        return

    await state.set_state(NewCounterpartyStates.creation_method)
    await callback.answer()
    await ask_verification_method(callback.message, data)


@router.callback_query(
    NewCounterpartyStates.creation_method,
    F.data.startswith("nc:create:method:"),
)
async def choose_method(callback: CallbackQuery, state: FSMContext):
    if not is_private_admin(callback):
        await callback.answer("Доступ запрещён", show_alert=True)
        return

    method = (callback.data or "").removeprefix("nc:create:method:")
    if method not in VERIFICATION_METHODS:
        await callback.answer("Неизвестный способ проверки", show_alert=True)
        return

    await state.update_data(verification_method=method)
    await state.set_state(NewCounterpartyStates.creation_comment)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(
        "Введите основание проверки (10–1000 символов).\n"
        "Например: кто и каким образом подтвердил полномочия представителя."
    )


@router.message(NewCounterpartyStates.creation_comment, F.text)
async def receive_comment(message: Message, state: FSMContext):
    if (
        message.from_user is None
        or not is_admin(message.from_user.id)
        or message.chat.type != ChatType.PRIVATE
    ):
        return

    comment = " ".join(message.text.split())
    if comment.startswith("/") or not 10 <= len(comment) <= 1000:
        await message.answer("Введите основание проверки: от 10 до 1000 символов.")
        return

    data = await state.get_data()
    name = data.get("counterparty_name")
    method = data.get("verification_method")
    if (
        not isinstance(name, str)
        or not duplicate_review_is_complete(data)
        or method not in VERIFICATION_METHODS
    ):
        await state.clear()
        await message.answer("Проверка устарела. Начните заново через /applications.")
        return

    audit_comment = build_audit_comment(data, comment)
    if len(audit_comment) > 1000:
        await message.answer(
            "Комментарий с учётом причины создания превышает 1000 символов. "
            "Сократите основание проверки."
        )
        return

    await state.update_data(verification_comment=comment)
    await state.set_state(NewCounterpartyStates.creation_confirmation)
    await message.answer(
        "⚠️ ОКОНЧАТЕЛЬНОЕ ПОДТВЕРЖДЕНИЕ\n\n"
        f"Заявка №{data['client_id']}\n"
        f"Создать контрагента: {name}\n\n"
        f"Проверка: {VERIFICATION_METHODS[method]}\n"
        f"Основание: {comment}\n"
        + (
            f"\n⚠️ Найдено совпадений: {data['checked_matches']}\n"
            f"Причина отдельной карточки: {data['duplicate_override_reason']}\n"
            if data["checked_matches"] > 0 else ""
        )
        + "\nСледующее нажатие действительно создаст карточку в МойСклад "
        "и активирует Telegram-клиента. Убедитесь, что проверка проведена.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text="✅ Создать и активировать",
                callback_data="nc:create:execute",
            )],
            [InlineKeyboardButton(
                text="❌ Отмена", callback_data="nc:name:cancel"
            )],
        ]),
    )


@router.callback_query(
    NewCounterpartyStates.creation_confirmation,
    F.data == "nc:create:execute",
)
async def execute_creation(callback: CallbackQuery, state: FSMContext):
    if not is_private_admin(callback):
        await callback.answer("Доступ запрещён", show_alert=True)
        return

    data = await state.get_data()
    client_id = data.get("client_id")
    name = data.get("counterparty_name")
    method = data.get("verification_method")
    comment = data.get("verification_comment")

    if (
        not isinstance(client_id, int) or client_id <= 0
        or not isinstance(name, str) or not 3 <= len(name) <= 150
        or not duplicate_review_is_complete(data)
        or method not in VERIFICATION_METHODS
        or not isinstance(comment, str) or not 10 <= len(comment) <= 1000
    ):
        await state.clear()
        await callback.answer("Данные проверки устарели", show_alert=True)
        return

    audit_comment = build_audit_comment(data, comment)
    if len(audit_comment) > 1000:
        await state.clear()
        await callback.answer("Слишком длинный комментарий решения", show_alert=True)
        return

    await callback.answer()
    created = None
    try:
        async with async_session_factory() as session:
            async with session.begin():
                # Блокировка ДО POST: предотвращает параллельное создание
                # по одной заявке разными администраторами.
                client = await get_client_for_review(session, client_id)
                # Важно: проверяем ДО необратимого POST в МойСклад.
                ensure_not_self_approval(
                    client_telegram_id=client.telegram_id,
                    admin_telegram_id=callback.from_user.id,
                )

                # Внешняя операция: PostgreSQL НЕ может отменить этот POST.
                created = await create_counterparty(name)

                decision_id = await activate_created_counterparty(
                    session=session,
                    client_id=client_id,
                    admin_telegram_id=callback.from_user.id,
                    counterparty_id=created["id"],
                    counterparty_name=created["name"],
                    verification_method=method,
                    comment=audit_comment,
                )

    except PilotWriteDenied as exc:
        await state.clear()
        await callback.message.edit_text(str(exc))
        return
    except PermissionError as exc:
        await state.clear()
        await callback.message.edit_text(
            f"⛔ {exc}\n\nКарточка в МойСклад не создавалась. "
            "Заявку должен подтвердить другой администратор."
        )
        return
    except httpx.HTTPStatusError as exc:
        logger.warning("МойСклад вернул HTTP %s", exc.response.status_code)
        await state.clear()
        await callback.message.edit_text(
            f"Ошибка МойСклад: HTTP {exc.response.status_code}.\n"
            "Проверьте справочник контрагентов перед повторной попыткой."
        )
        return
    except httpx.RequestError as exc:
        logger.warning("Не удалось получить ответ от МойСклад: %s", type(exc).__name__)
        await state.clear()
        await callback.message.edit_text(
            "⚠️ Ответ от МойСклад не получен.\n"
            "Карточка МОГЛА быть создана. Проверьте её по названию вручную, "
            "прежде чем повторять создание.\n"
            "Если карточка есть, привяжите её через обычный поиск заявки."
        )
        return
    except Exception:
        logger.exception("Ошибка создания/активации клиента №%s", client_id)
        await state.clear()
        if created is not None:
            await callback.message.edit_text(
                "⚠️ Карточка создана в МойСклад, но активация в PostgreSQL "
                "не подтверждена. НЕ создавайте её повторно.\n\n"
                f"Название: {created['name']}\nUUID: {created['id']}\n"
                "Откройте заявку и привяжите уже созданного контрагента "
                "через поиск в МойСклад."
            )
        else:
            await callback.message.edit_text(
                "⚠️ Операция не завершена. Подробности в журнале бота.\n"
                "Проверьте заявку и справочник МойСклад перед повторной попыткой."
            )
        return

    # Успешный выход из session.begin() означает COMMIT.
    await state.clear()
    try:
        sent = await notify_registration_result(
            bot=callback.bot,
            client_id=client_id,
            expected_status="active",
        )
    except Exception:
        logger.exception("Не удалось проверить/доставить уведомление клиента №%s", client_id)
        sent = False

    await callback.message.edit_text(
        "✅ Новый контрагент создан, регистрация подтверждена!\n\n"
        f"Заявка №{client_id}\n"
        f"МойСклад: {created['name']}\n"
        f"UUID: {created['id']}\n"
        "Статус: active\n"
        f"Решение №{decision_id}\n\n"
        + ("Клиенту отправлено уведомление." if sent else "Уведомление клиенту не отправлено."),
    )
