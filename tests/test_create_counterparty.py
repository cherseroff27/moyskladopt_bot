
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx

from app.integrations.moysklad import client as ms_client


async def main():
    # Имитируем UUID, который вернул бы МойСклад.
    counterparty_id = str(uuid4())

    # Формируем подставной HTTP-ответ.
    response = httpx.Response(
        status_code=201,
        json={
            "id": counterparty_id,
            "name": "Кафе Уют",
        },
        request=httpx.Request(
            "POST",
            "https://api.moysklad.ru/api/remap/1.2/entity/counterparty",
        ),
    )

    # Создаём имитацию HTTP-клиента.
    mock_client = AsyncMock()
    mock_client.post.return_value = response
    mock_client.__aenter__.return_value = mock_client

    # Подменяем реальный HTTP-клиент и настройки.
    with (
        patch.object(
            ms_client.httpx,
            "AsyncClient",
            return_value=mock_client,
        ) as mock_factory,
        patch.object(
            ms_client,
            "settings",
            SimpleNamespace(moysklad_token="test-token"),
        ),
    ):
        result = await ms_client.create_counterparty(
            "  Кафе Уют  "
        )

        # Тест 1. Проверяем ответ функции.
        assert result == {
            "id": counterparty_id,
            "name": "Кафе Уют",
        }

        print("Тест 1: получение UUID — OK")

        # Тест 2. Проверяем подготовленный POST.
        mock_client.post.assert_awaited_once_with(
            "/api/remap/1.2/entity/counterparty",
            json={"name": "Кафе Уют"},
        )

        headers = mock_factory.call_args.kwargs["headers"]

        assert headers["Accept"] == (
            "application/json;charset=utf-8"
        )
        assert headers["Content-Type"] == "application/json"

        print("Тест 2: POST-запрос и заголовки — OK")

        # Тест 3. Пустое название запрещено.
        try:
            await ms_client.create_counterparty("   ")
        except ValueError:
            print("Тест 3: пустое название запрещено — OK")
        else:
            raise AssertionError(
                "Функция разрешила пустое название"
            )

    print("\nВсе тесты завершены.")
    print("Реальные запросы в МойСклад не отправлялись.")


if __name__ == "__main__":
    asyncio.run(main())
