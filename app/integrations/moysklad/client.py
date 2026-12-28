import httpx

import asyncio

from uuid import UUID
from app.core.config import settings


MOYSKLAD_API_URL = "https://api.moysklad.ru"

_moysklad_http_client: httpx.AsyncClient | None = None


def get_moysklad_http_client() -> httpx.AsyncClient:
    global _moysklad_http_client

    if (
        _moysklad_http_client is not None
        and not _moysklad_http_client.is_closed
    ):
        return _moysklad_http_client

    token = settings.moysklad_token

    if not token:
        raise RuntimeError("Не указан MOYSKLAD_TOKEN")

    _moysklad_http_client = httpx.AsyncClient(
        base_url=MOYSKLAD_API_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json;charset=utf-8",
            "Content-Type": "application/json",
        },
        timeout=15.0,
        trust_env=True,
        limits=httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=60.0,
        ),
    )

    return _moysklad_http_client


async def close_moysklad_http_client() -> None:
    global _moysklad_http_client

    if _moysklad_http_client is not None:
        await _moysklad_http_client.aclose()
        _moysklad_http_client = None


async def search_counterparties(
    query: str,
    limit: int = 10,
) -> list[dict[str, str]]:

    # Проверяем параметры поиска.
    query = query.strip()

    if not query:
        raise ValueError(
            "Поисковый запрос не может быть пустым"
        )

    if not 1 <= limit <= 100:
        raise ValueError(
            "Лимит должен быть от 1 до 100"
        )

    # Формируем параметры запроса к МойСклад.
    params = {
        "search": query,
        "limit": limit,
    }

    # Получаем общий HTTP-клиент.
    client = get_moysklad_http_client()

    for attempt in range(1, 4):
        try:
            response = await client.get(
                "/api/remap/1.2/entity/counterparty",
                params=params,
                timeout=httpx.Timeout(
                    10.0,
                    connect=6.0,
                ),
            )

            response.raise_for_status()
            data = response.json()
            break

        except (httpx.ConnectTimeout, httpx.ConnectError) as error:
            print(
                f"[МОЙСКЛАД] Попытка {attempt}/3: "
                f"{type(error).__name__}"
            )

            if attempt == 3:
                raise

            await asyncio.sleep(attempt)

    # Формируем список найденных контрагентов.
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


async def create_counterparty(
    name: str,
) -> dict[str, str]:
    """
    Создаёт контрагента в МойСклад.

    Возвращает UUID и название созданной карточки.
    """

    from app.core.production_pilot import guard_moysklad_write
    guard_moysklad_write()

    name = " ".join(name.split())

    if not 3 <= len(name) <= 150:
        raise ValueError(
            "Название должно содержать от 3 до 150 символов"
        )

    payload = {
        "name": name,
    }

    # Используем общий HTTP-клиент.
    client = get_moysklad_http_client()

    # ВАЖНО: POST может создать запись на сервере,
    # даже если ответ потеряется из-за сбоя сети.
    # Поэтому автоматически не повторяем запрос.
    response = await client.post(
        "/api/remap/1.2/entity/counterparty",
        json=payload,
    )

    response.raise_for_status()

    data = response.json()

    return {
        "id": str(UUID(data["id"])),
        "name": data["name"],
    }


async def find_possible_counterparties(
    organization_name: str,
) -> list[dict[str, str]]:
    """
    Ищет возможные совпадения перед созданием
    нового контрагента.

    Ничего не создаёт и не изменяет.
    """

    name = " ".join(organization_name.split())

    if not name:
        raise ValueError(
            "Название организации не может быть пустым"
        )

    # Сначала ищем по полному названию.
    search_queries = [name]

    # Затем выбираем характерное слово из названия.
    common_words = {
        "ооо", "ип", "ао", "пао",
        "кафе", "ресторан", "магазин",
        "пекарня", "столовая", "кофейня",
    }

    words = [
        word.strip('«»".,()')
        for word in name.split()
    ]

    meaningful_words = [
        word
        for word in words
        if len(word) >= 3
        and word.casefold() not in common_words
    ]

    if meaningful_words:
        keyword = max(meaningful_words, key=len)

        if keyword.casefold() != name.casefold():
            search_queries.append(keyword)

    # Объединяем результаты, исключая повторы по UUID.
    found = {}

    for query in search_queries:
        print(
            f"[МОЙСКЛАД] Начинаем поиск: {query!r}"
        )

        counterparties = await search_counterparties(
            query=query,
            limit=100,
        )

        print(
            f"[МОЙСКЛАД] Поиск завершён: {query!r}. "
            f"Результатов: {len(counterparties)}"
        )

        for counterparty in counterparties:
            found[counterparty["id"]] = counterparty

    return list(found.values())
