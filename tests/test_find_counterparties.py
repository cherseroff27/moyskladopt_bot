"""Unit tests for finding potential MoySklad counterparties.

Run from the project root:
    python -m unittest tests.test_find_counterparties -v

All search_counterparties calls are mocked: no HTTP requests or DB access.
"""

import unittest
from unittest.mock import AsyncMock, call, patch

from app.integrations.moysklad import client as ms_client


class FindCounterpartiesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Patch the lower-level HTTP-backed search, not the function under test.
        self.search_patcher = patch.object(
            ms_client,
            "search_counterparties",
            new_callable=AsyncMock,
        )
        self.mock_search = self.search_patcher.start()
        self.addCleanup(self.search_patcher.stop)
        self.mock_search.return_value = []

    async def test_01_combines_full_name_and_keyword_results(self):
        async def fake_search(query: str, limit: int = 10):
            data = {
                "Кафе Уют": [{"id": "counterparty-1", "name": "Кафе Уют"}],
                "Уют": [
                    {"id": "counterparty-1", "name": "Кафе Уют"},
                    {"id": "counterparty-2", "name": 'ИП Иванов — кафе "Уют"'},
                ],
            }
            return data.get(query, [])

        self.mock_search.side_effect = fake_search

        result = await ms_client.find_possible_counterparties("  Кафе Уют  ")

        self.assertEqual(
            [item["id"] for item in result],
            ["counterparty-1", "counterparty-2"],
        )
        self.assertEqual(
            self.mock_search.await_args_list,
            [call(query="Кафе Уют", limit=100), call(query="Уют", limit=100)],
        )

    async def test_02_duplicate_ids_are_removed(self):
        async def fake_search(query: str, limit: int = 10):
            if query == "Кафе Уют":
                return [{"id": "same-id", "name": "Старое название"}]
            return [
                {"id": "same-id", "name": "Обновлённое название"},
                {"id": "another-id", "name": "Другая организация"},
            ]

        self.mock_search.side_effect = fake_search

        result = await ms_client.find_possible_counterparties("Кафе Уют")

        self.assertEqual(len(result), 2)
        self.assertEqual(len({item["id"] for item in result}), 2)
        self.assertEqual(result[0]["name"], "Обновлённое название")

    async def test_03_normalizes_whitespace_and_uses_limit_100(self):
        await ms_client.find_possible_counterparties("  Кафе   Уют \n ")

        self.assertEqual(
            self.mock_search.await_args_list,
            [call(query="Кафе Уют", limit=100), call(query="Уют", limit=100)],
        )

    async def test_04_empty_organization_name_is_rejected(self):
        for invalid_name in ("", "   ", "\t\n  "):
            with self.subTest(organization_name=repr(invalid_name)):
                with self.assertRaises(ValueError):
                    await ms_client.find_possible_counterparties(invalid_name)

        self.mock_search.assert_not_awaited()

    async def test_05_single_meaningful_word_is_searched_once(self):
        result = await ms_client.find_possible_counterparties("Уют")

        self.assertEqual(result, [])
        self.mock_search.assert_awaited_once_with(query="Уют", limit=100)

    async def test_06_chooses_longest_meaningful_word(self):
        await ms_client.find_possible_counterparties("  ООО   «Северная Звезда»  ")

        self.assertEqual(
            self.mock_search.await_args_list,
            [
                call(query="ООО «Северная Звезда»", limit=100),
                call(query="Северная", limit=100),
            ],
        )

    async def test_07_all_common_words_produce_only_one_query(self):
        await ms_client.find_possible_counterparties("Кафе Ресторан")

        self.mock_search.assert_awaited_once_with(
            query="Кафе Ресторан", limit=100
        )

    async def test_08_empty_search_results_return_empty_list(self):
        result = await ms_client.find_possible_counterparties("Кафе Уют")

        self.assertEqual(result, [])
        self.assertEqual(self.mock_search.await_count, 2)

    async def test_09_search_failure_is_propagated(self):
        self.mock_search.side_effect = RuntimeError("Тестовый сбой поиска")

        with self.assertRaisesRegex(RuntimeError, "Тестовый сбой поиска"):
            await ms_client.find_possible_counterparties("Кафе Уют")

        self.mock_search.assert_awaited_once_with(query="Кафе Уют", limit=100)


if __name__ == "__main__":
    unittest.main()
