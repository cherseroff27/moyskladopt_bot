
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.registration_decision import RegistrationDecision


async def create_registration_decision(
    session: AsyncSession,
    client_id: int,
    admin_telegram_id: int,
    decision: str,
    moysklad_id: str | None = None,
    verification_method: str | None = None,
    comment: str | None = None,
) -> RegistrationDecision:

    registration_decision = RegistrationDecision(
        client_id=client_id,
        admin_telegram_id=admin_telegram_id,
        decision=decision,
        moysklad_id=moysklad_id,
        verification_method=verification_method,
        comment=comment,
    )

    session.add(registration_decision)

    await session.flush()

    return registration_decision
