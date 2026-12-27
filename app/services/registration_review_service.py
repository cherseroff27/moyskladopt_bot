
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import is_admin
from app.integrations.moysklad.client import get_counterparty
from app.models.client import Client
from app.repositories.registration_decision import (
    create_registration_decision,
)
from app.models.registration_decision import RegistrationDecision


VERIFICATION_METHODS = {
    "company_call": "Звонок по проверенному номеру организации",
    "in_person": "Личная проверка представителя",
    "manager_confirmation": "Подтверждение ответственным сотрудником",
}


class RegistrationReviewConflict(ValueError):
    """Карточка регистрации устарела."""


async def check_revision(session, client_id: int, expected_revision: str | None) -> None:
    if expected_revision is None:
        return  # Старые Telegram-обработчики продолжают работать как раньше.
    current = await session.scalar(select(func.max(RegistrationDecision.id))
                                   .where(RegistrationDecision.client_id == client_id))
    if str(current or 0) != expected_revision:
        raise RegistrationReviewConflict("Решение по регистрации уже изменилось. Обновите карточку.")


def ensure_not_self_approval(
    *,
    client_telegram_id: int,
    admin_telegram_id: int,
) -> None:
    """Администратор не может одобрить собственную заявку."""
    if client_telegram_id == admin_telegram_id:
        raise PermissionError(
            "Нельзя подтверждать собственную заявку. "
            "Её должен проверить другой администратор."
        )


async def get_client_for_review(
    session: AsyncSession,
    client_id: int,
) -> Client:

    stmt = (
        select(Client)
        .where(Client.id == client_id)
        .with_for_update()
    )

    result = await session.execute(stmt)
    client = result.scalar_one_or_none()

    if client is None:
        raise ValueError("Клиент не найден")

    if client.registration_status != "awaiting_verification":
        raise RegistrationReviewConflict(
            "Заявка уже обработана или недоступна"
        )

    return client


async def approve_registration(
    session: AsyncSession,
    client_id: int,
    admin_telegram_id: int,
    counterparty_id: str,
    verification_method: str,
    comment: str,
    expected_revision: str | None = None,
) -> int:

    if not is_admin(admin_telegram_id):
        raise PermissionError(
            "Недостаточно прав для подтверждения регистрации"
        )

    if verification_method not in VERIFICATION_METHODS:
        raise ValueError("Неизвестный способ проверки")

    comment = comment.strip()

    if not 10 <= len(comment) <= 1000:
        raise ValueError(
            "Укажите основание проверки "
            "длиной от 10 до 1000 символов"
        )

    try:
        counterparty_id = str(UUID(counterparty_id))
    except ValueError as exc:
        raise ValueError(
            "Некорректный UUID контрагента"
        ) from exc

    # Запрос к внешнему API выполняем до блокировки
    # строки клиента в PostgreSQL.
    counterparty = await get_counterparty(counterparty_id)

    if counterparty.get("id") != counterparty_id:
        raise ValueError(
            "ID полученного контрагента не совпадает"
        )

    if counterparty.get("archived") is not False:
        raise ValueError(
            "Контрагент архивный или его статус неизвестен"
        )

    # Получаем клиента с блокировкой строки.
    client = await get_client_for_review(
        session=session,
        client_id=client_id,
    )

    await check_revision(session, client_id, expected_revision)

    # Защита на уровне сервиса, независимо от Telegram-обработчика.
    ensure_not_self_approval(
        client_telegram_id=client.telegram_id,
        admin_telegram_id=admin_telegram_id,
    )

    # Сохраняем административное решение.
    decision = await create_registration_decision(
        session=session,
        client_id=client.id,
        admin_telegram_id=admin_telegram_id,
        decision="approved",
        moysklad_id=counterparty_id,
        verification_method=verification_method,
        comment=comment,
    )

    # Обновляем клиента в той же транзакции.
    client.moysklad_id = counterparty_id
    client.registration_status = "active"

    await session.flush()

    return decision.id


async def reject_registration(
    session: AsyncSession,
    client_id: int,
    admin_telegram_id: int,
    reason: str,
    expected_revision: str | None = None,
) -> int:

    if not is_admin(admin_telegram_id):
        raise PermissionError(
            "Недостаточно прав для отклонения регистрации"
        )

    reason = reason.strip()

    if not 10 <= len(reason) <= 1000:
        raise ValueError(
            "Укажите причину отказа "
            "длиной от 10 до 1000 символов"
        )

    client = await get_client_for_review(
        session=session,
        client_id=client_id,
    )

    await check_revision(session, client_id, expected_revision)

    decision = await create_registration_decision(
        session=session,
        client_id=client.id,
        admin_telegram_id=admin_telegram_id,
        decision="rejected",
        comment=reason,
    )

    client.moysklad_id = None
    client.registration_status = "rejected"

    await session.flush()

    return decision.id


async def revoke_registration_approval(
    session: AsyncSession,
    client_id: int,
    original_decision_id: int,
    admin_telegram_id: int,
    reason: str,
) -> int:

    if not is_admin(admin_telegram_id):
        raise PermissionError(
            "Недостаточно административных прав"
        )

    reason = reason.strip()

    if not 10 <= len(reason) <= 1000:
        raise ValueError(
            "Причина отмены должна содержать "
            "от 10 до 1000 символов"
        )

    if client_id <= 0 or original_decision_id <= 0:
        raise ValueError(
            "Некорректный идентификатор"
        )

    # Блокируем клиента на время транзакции.
    stmt = (
        select(Client)
        .where(Client.id == client_id)
        .with_for_update()
    )

    result = await session.execute(stmt)
    client = result.scalar_one_or_none()

    if client is None:
        raise ValueError("Клиент не найден")

    if client.registration_status != "active":
        raise ValueError(
            "Клиент не находится в статусе active"
        )

    # Проверяем последнее административное решение.
    decision_stmt = (
        select(RegistrationDecision)
        .where(
            RegistrationDecision.client_id == client_id
        )
        .order_by(RegistrationDecision.id.desc())
        .limit(1)
    )

    decision_result = await session.execute(
        decision_stmt
    )

    last_decision = decision_result.scalar_one_or_none()

    if (
        last_decision is None
        or last_decision.id != original_decision_id
        or last_decision.decision != "approved"
        or last_decision.moysklad_id != client.moysklad_id
    ):
        raise ValueError(
            "Указанное подтверждение не является "
            "последним действующим решением"
        )

    # Создаём новую запись, сохраняя историю.
    new_decision = await create_registration_decision(
        session=session,
        client_id=client.id,
        admin_telegram_id=admin_telegram_id,
        decision="approval_revoked",
        moysklad_id=client.moysklad_id,
        comment=(
            f"Отмена решения №{original_decision_id}. "
            f"Причина: {reason}"
        ),
    )

    client.registration_status = "awaiting_verification"
    client.moysklad_id = None

    await session.flush()

    return new_decision.id

async def revoke_registration_rejection(
    session: AsyncSession,
    client_id: int,
    original_decision_id: int,
    admin_telegram_id: int,
    reason: str,
) -> int:

    if not is_admin(admin_telegram_id):
        raise PermissionError(
            "Недостаточно административных прав"
        )

    reason = reason.strip()

    if not 10 <= len(reason) <= 1000:
        raise ValueError(
            "Причина отмены должна содержать "
            "от 10 до 1000 символов"
        )

    if client_id <= 0 or original_decision_id <= 0:
        raise ValueError(
            "Некорректный идентификатор"
        )

    # Блокируем строку клиента.
    stmt = (
        select(Client)
        .where(Client.id == client_id)
        .with_for_update()
    )

    result = await session.execute(stmt)
    client = result.scalar_one_or_none()

    if client is None:
        raise ValueError("Клиент не найден")

    if client.registration_status != "rejected":
        raise ValueError(
            "Клиент не находится в статусе rejected"
        )

    # Получаем последнее административное решение.
    decision_stmt = (
        select(RegistrationDecision)
        .where(
            RegistrationDecision.client_id == client_id
        )
        .order_by(RegistrationDecision.id.desc())
        .limit(1)
    )

    result = await session.execute(decision_stmt)
    last_decision = result.scalar_one_or_none()

    if (
        last_decision is None
        or last_decision.id != original_decision_id
        or last_decision.decision != "rejected"
    ):
        raise ValueError(
            "Указанное отклонение не является "
            "последним действующим решением"
        )

    # Фиксируем отмену в журнале.
    new_decision = await create_registration_decision(
        session=session,
        client_id=client.id,
        admin_telegram_id=admin_telegram_id,
        decision="rejection_revoked",
        comment=(
            f"Отмена решения №{original_decision_id}. "
            f"Причина: {reason}"
        ),
    )

    # Возвращаем клиента на проверку.
    client.registration_status = "awaiting_verification"
    client.moysklad_id = None

    await session.flush()

    return new_decision.id