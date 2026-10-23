import httpx

from uuid import UUID
from app.core.config import settings


MOYSKLAD_API_URL = "https://api.moysklad.ru"


async def search_counterparties(
    query: str,
    limit: int = 10,
) -> list[dict[str, str]]:

    query = query.strip()

    if not query:
        raise ValueError(
            "Поисковый запрос не может быть пустым"
        )

    if not 1 <= limit <= 100:
        raise ValueError(
            "Лимит должен быть от 1 до 100"
        )

    token = settings.moysklad_token

    if not token:
        raise RuntimeError(
            "Не указан MOYSKLAD_TOKEN"
        )

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json;charset=utf-8",
    }

    params = {
        "search": query,
        "limit": limit,
    }

    async with httpx.AsyncClient(
        base_url=MOYSKLAD_API_URL,
        headers=headers,
        timeout=15.0,
    ) as client:

        response = await client.get(
            "/api/remap/1.2/entity/counterparty",
            params=params,
        )

        response.raise_for_status()

        data = response.json()

    counterparties = []

    for item in data.get("rows", []):
        counterparties.append({
            "id": item["id"],
            "name": item["name"],
        })

    return counterparties

async def get_counterparty(
    counterparty_id: str,
) -> dict:

    # Проверяем формат UUID.
    try:
        counterparty_id = str(UUID(counterparty_id))
    except ValueError as exc:
        raise ValueError(
            "Некорректный ID контрагента"
        ) from exc

    token = settings.moysklad_token

    if not token:
        raise RuntimeError(
            "Не указан MOYSKLAD_TOKEN"
        )

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json;charset=utf-8",
    }

    async with httpx.AsyncClient(
        base_url=MOYSKLAD_API_URL,
        headers=headers,
        timeout=15.0,
    ) as client:

        response = await client.get(
            f"/api/remap/1.2/entity/counterparty/{counterparty_id}"
        )

        response.raise_for_status()

        data = response.json()

    return {
        "id": data["id"],
        "name": data.get("name"),
        "legal_title": data.get("legalTitle"),
        "inn": data.get("inn"),
        "phone": data.get("phone"),
        "email": data.get("email"),
        "archived": data.get("archived", False),
    }