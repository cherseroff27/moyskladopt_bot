
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import is_admin
from app.integrations.moysklad.client import get_counterparty
from app.models.client import Client
from app.repositories.registration_decision import (
    create_registration_decision,
)


VERIFICATION_METHODS = {
    "company_call": "Звонок по проверенному номеру организации",
    "in_person": "Личная проверка представителя",
    "manager_confirmation": "Подтверждение ответственным сотрудником",
}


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
        raise ValueError(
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
    counterparty = await get_counterparty(
        counterparty_id
    )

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
