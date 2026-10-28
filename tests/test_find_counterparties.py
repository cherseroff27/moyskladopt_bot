
import asyncio
from unittest.mock import AsyncMock, patch

from app.integrations.moysklad import client as ms_client


async def main():
    # Имитируем результаты поиска в МойСклад.
    async def fake_search(query: str, limit: int = 10):
        results = {
            "Кафе Уют": [
                {
                    "id": "counterparty-1",
                    "name": "Кафе Уют",
                },
            ],
            "Уют": [
                {
                    "id": "counterparty-1",
                    "name": "Кафе Уют",
                },
                {
                    "id": "counterparty-2",
                    "name": 'ИП Иванов — кафе "Уют"',
                },
            ],
        }
        return results.get(query, [])

    with patch.object(
        ms_client,
        "search_counterparties",
        new_callable=AsyncMock,
        side_effect=fake_search,
    ) as mock_search:

        # Тест 1: поиск по двум вариантам названия.
        result = await ms_client.find_possible_counterparties(
            "  Кафе Уют  "
        )

        assert len(result) == 2
        print("Тест 1: поиск по названию и ключевому слову — OK")

        # Тест 2: одинаковые UUID не повторяются.
        ids = [item["id"] for item in result]

        assert len(ids) == len(set(ids))
        assert set(ids) == {
            "counterparty-1",
            "counterparty-2",
        }

        print("Тест 2: удаление дубликатов по UUID — OK")

        # Тест 3: проверяем поисковые запросы.
        assert mock_search.await_count == 2

        assert [
                   call.kwargs["query"]
                   for call in mock_search.await_args_list
               ] == ["Кафе Уют", "Уют"]

        # Проверяем, что используется лимит 100.
        assert all(
            call.kwargs["limit"] == 100
            for call in mock_search.await_args_list
        )

        print("Тест 3: формирование поисковых запросов — OK")

        # Тест 4: пустое название запрещено.
        try:
            await ms_client.find_possible_counterparties("   ")
        except ValueError:
            print("Тест 4: пустое название запрещено — OK")
        else:
            raise AssertionError(
                "Пустое название было принято"
            )

    print("\nВсе четыре теста успешно завершены.")
    print("Реальные запросы к МойСклад не выполнялись.")


if __name__ == "__main__":
    asyncio.run(main())
