from sqlalchemy.dialects.postgresql import insert
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client


async def get_client_by_telegram_id(
    session: AsyncSession,
    telegram_id: int,
) -> Client | None:

    stmt = select(Client).where(
        Client.telegram_id == telegram_id
    )

    result = await session.execute(stmt)

    return result.scalar_one_or_none()


async def create_client(
    session: AsyncSession,
    telegram_id: int,
) -> Client:

    client = Client(
        telegram_id=telegram_id,
        registration_status="pending",
    )

    session.add(client)

    await session.flush()

    return client


async def get_or_create_client(
    session: AsyncSession,
    telegram_id: int,
) -> Client:

    stmt = (
        insert(Client)
        .values(
            telegram_id=telegram_id,
            registration_status="pending",
        )
        .on_conflict_do_nothing(
            index_elements=[Client.telegram_id]
        )
    )

    await session.execute(stmt)

    client = await get_client_by_telegram_id(
        session,
        telegram_id,
    )

    if client is None:
        raise RuntimeError(
            "Не удалось получить клиента после регистрации"
        )

    return client


async def update_client_registration(
    session: AsyncSession,
    client: Client,
    full_name: str,
    phone: str,
    business_type: str,
    organization_name: str,
) -> Client:

    client.full_name = full_name
    client.phone = phone
    client.business_type = business_type
    client.organization_name = organization_name

    client.registration_status = "awaiting_verification"

    await session.flush()

    return client
