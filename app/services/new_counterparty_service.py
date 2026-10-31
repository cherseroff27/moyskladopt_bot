"""Активация клиента после создания его контрагента в МойСклад.

Сервис вызывается внутри session.begin(); сам COMMIT не выполняет.
"""
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import is_admin
from app.repositories.registration_decision import create_registration_decision
from app.services.registration_review_service import (
    VERIFICATION_METHODS,
    ensure_not_self_approval,
    get_client_for_review,
)


async def activate_created_counterparty(
    session: AsyncSession,
    *,
    client_id: int,
    admin_telegram_id: int,
    counterparty_id: str,
    counterparty_name: str,
    verification_method: str,
    comment: str,
) -> int:
    """Записывает решение approved и переводит клиента в active.

    Доверенный UUID передаётся только после успешного POST к МойСклад.
    """
    if not is_admin(admin_telegram_id):
        raise PermissionError("Нет прав администратора")
    if verification_method not in VERIFICATION_METHODS:
        raise ValueError("Недопустимый способ проверки")

    comment = comment.strip()
    if not 10 <= len(comment) <= 1000:
        raise ValueError("Основание проверки: от 10 до 1000 символов")

    counterparty_id = str(UUID(counterparty_id))
    client = await get_client_for_review(session, client_id)
    ensure_not_self_approval(
        client_telegram_id=client.telegram_id,
        admin_telegram_id=admin_telegram_id,
    )

    decision = await create_registration_decision(
        session=session,
        client_id=client.id,
        admin_telegram_id=admin_telegram_id,
        decision="approved",
        moysklad_id=counterparty_id,
        verification_method=verification_method,
        comment=f"Новый контрагент '{counterparty_name}'. {comment}",
    )
    client.moysklad_id = counterparty_id
    client.registration_status = "active"
    await session.flush()
    return decision.id
