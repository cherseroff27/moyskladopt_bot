from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.repositories.client import (
    get_or_create_client,
    get_client_by_telegram_id,
    update_client_registration,
)


async def start_registration(
    session: AsyncSession,
    telegram_id: int,
) -> Client:
    if telegram_id <= 0:
        raise ValueError(
            "Telegram ID должен быть положительным числом"
        )

    client = await get_or_create_client(
        session=session,
        telegram_id=telegram_id,
    )

    return client


async def submit_registration(
    session: AsyncSession,
    telegram_id: int,
    full_name: str,
    phone: str,
    business_type: str,
    organization_name: str,
) -> Client:

    full_name = full_name.strip()
    phone = phone.strip()
    business_type = business_type.strip()
    organization_name = organization_name.strip()

    if not full_name or len(full_name) > 150:
        raise ValueError("Некорректное имя клиента")

    if not phone or len(phone) > 30:
        raise ValueError("Некорректный номер телефона")

    if not business_type or len(business_type) > 100:
        raise ValueError("Некорректный вид деятельности")

    if not organization_name or len(organization_name) > 200:
        raise ValueError("Некорректное название организации")

    client = await get_client_by_telegram_id(
        session,
        telegram_id,
    )

    if client is None:
        raise ValueError("Клиент не найден")

    if client.registration_status != "pending":
        raise ValueError(
            "Регистрация не находится в состоянии заполнения"
        )

    return await update_client_registration(
        session=session,
        client=client,
        full_name=full_name,
        phone=phone,
        business_type=business_type,
        organization_name=organization_name,
    )
