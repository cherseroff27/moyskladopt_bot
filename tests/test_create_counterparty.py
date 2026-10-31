"""Tests for creating a MoySklad counterparty without real HTTP requests.

Run from the project root:
    python -m unittest tests.test_create_counterparty -v

The HTTP-client getter is mocked before create_counterparty() can call it.
No MoySklad API or PostgreSQL connection is needed.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import httpx

from app.integrations.moysklad import client as ms_client


ENDPOINT = "/api/remap/1.2/entity/counterparty"
REQUEST = httpx.Request("POST", f"https://api.moysklad.ru{ENDPOINT}")


def fake_response(status_code=201, *, data=None):
    if data is None:
        data = {"id": str(uuid4()), "name": "Кафе Уют"}
    return httpx.Response(status_code=status_code, json=data, request=REQUEST)


class CreateCounterpartyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Patch the client's *getter*, not httpx.AsyncClient: the app uses a
        # shared/cached client, so patching its constructor is not sufficient.
        self.http_client = Mock()
        self.http_client.post = AsyncMock()
        self.getter_patch = patch.object(
            ms_client,
            "get_moysklad_http_client",
            return_value=self.http_client,
        )
        self.mock_getter = self.getter_patch.start()
        self.addCleanup(self.getter_patch.stop)

    async def test_01_success_returns_uuid_and_name(self):
        counterparty_id = str(uuid4())
        self.http_client.post.return_value = fake_response(
            data={"id": counterparty_id, "name": "Кафе Уют"}
        )

        result = await ms_client.create_counterparty("Кафе Уют")

        self.assertEqual(result, {"id": counterparty_id, "name": "Кафе Уют"})
        self.mock_getter.assert_called_once_with()
        self.http_client.post.assert_awaited_once_with(
            ENDPOINT, json={"name": "Кафе Уют"}
        )

    async def test_02_whitespace_is_normalized_in_post_body(self):
        self.http_client.post.return_value = fake_response()

        await ms_client.create_counterparty("  Кафе \t  Уют\n  ")

        self.http_client.post.assert_awaited_once_with(
            ENDPOINT, json={"name": "Кафе Уют"}
        )

    async def test_03_invalid_name_is_rejected_before_http(self):
        for name in ("", "  ", "\t\n", "АБ", "А" * 151):
            with self.subTest(name=repr(name)):
                with self.assertRaises(ValueError):
                    await ms_client.create_counterparty(name)

        self.mock_getter.assert_not_called()
        self.http_client.post.assert_not_awaited()

    async def test_04_name_length_boundaries_are_allowed(self):
        for name in ("А" * 3, "А" * 150):
            with self.subTest(length=len(name)):
                self.http_client.post.reset_mock()
                self.http_client.post.return_value = fake_response(
                    data={"id": str(uuid4()), "name": name}
                )

                result = await ms_client.create_counterparty(name)

                self.assertEqual(result["name"], name)
                self.http_client.post.assert_awaited_once_with(
                    ENDPOINT, json={"name": name}
                )

    async def test_05_http_error_is_propagated_without_retry(self):
        for status_code in (400, 409, 500):
            with self.subTest(status_code=status_code):
                self.http_client.post.reset_mock()
                self.http_client.post.return_value = fake_response(
                    status_code=status_code,
                    data={"errors": [{"error": "Тестовая ошибка"}]},
                )

                with self.assertRaises(httpx.HTTPStatusError):
                    await ms_client.create_counterparty("Кафе Уют")

                self.http_client.post.assert_awaited_once_with(
                    ENDPOINT, json={"name": "Кафе Уют"}
                )

    async def test_06_network_error_is_not_retried(self):
        for error_type in (httpx.ConnectError, httpx.ReadTimeout):
            with self.subTest(error=error_type.__name__):
                self.http_client.post.reset_mock()
                self.http_client.post.side_effect = error_type(
                    "Тестовый сетевой сбой", request=REQUEST
                )

                with self.assertRaises(error_type):
                    await ms_client.create_counterparty("Кафе Уют")

                self.http_client.post.assert_awaited_once_with(
                    ENDPOINT, json={"name": "Кафе Уют"}
                )

    async def test_07_invalid_uuid_in_response_is_rejected(self):
        self.http_client.post.return_value = fake_response(
            data={"id": "not-a-uuid", "name": "Кафе Уют"}
        )

        with self.assertRaises(ValueError):
            await ms_client.create_counterparty("Кафе Уют")

    async def test_08_missing_id_in_response_is_rejected(self):
        self.http_client.post.return_value = fake_response(
            data={"name": "Кафе Уют"}
        )

        with self.assertRaises(KeyError):
            await ms_client.create_counterparty("Кафе Уют")

    async def test_09_missing_name_in_response_is_rejected(self):
        self.http_client.post.return_value = fake_response(
            data={"id": str(uuid4())}
        )

        with self.assertRaises(KeyError):
            await ms_client.create_counterparty("Кафе Уют")


class MoyskladHTTPClientConfigTests(unittest.TestCase):
    def test_10_factory_uses_token_and_json_headers(self):
        mock_http_client = Mock()
        with (
            patch.object(ms_client, "_moysklad_http_client", None),
            patch.object(
                ms_client, "settings",
                SimpleNamespace(moysklad_token="test-token-not-real"),
            ),
            patch.object(
                ms_client.httpx,
                "AsyncClient",
                return_value=mock_http_client,
            ) as mock_factory,
        ):
            client = ms_client.get_moysklad_http_client()

        self.assertIs(client, mock_http_client)
        mock_factory.assert_called_once()
        kwargs = mock_factory.call_args.kwargs
        self.assertEqual(kwargs["base_url"], "https://api.moysklad.ru")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-token-not-real")
        self.assertEqual(kwargs["headers"]["Accept"], "application/json;charset=utf-8")
        self.assertEqual(kwargs["headers"]["Content-Type"], "application/json")

    def test_11_missing_token_prevents_client_creation(self):
        with (
            patch.object(ms_client, "_moysklad_http_client", None),
            patch.object(ms_client, "settings", SimpleNamespace(moysklad_token=None)),
            patch.object(ms_client.httpx, "AsyncClient") as mock_factory,
        ):
            with self.assertRaises(RuntimeError):
                ms_client.get_moysklad_http_client()

        mock_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
