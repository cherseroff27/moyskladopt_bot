"""The independent current report must be complete and numerically safe."""
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "55432")
os.environ.setdefault("DB_NAME", "moyskladopt_bot_test_db")
os.environ.setdefault("DB_USER", "bot_user")
os.environ.setdefault("DB_PASSWORD", "not-a-real-password")

from app.integrations.moysklad.stock_current import fetch_current_values

ITEM = "11111111-1111-4111-8111-111111111111"


class CurrentStockReportTests(unittest.IsolatedAsyncioTestCase):
    async def test_zero_lines_are_explicitly_requested_and_read(self):
        response = Mock()
        response.json.return_value = [{"assortmentId": ITEM, "stock": 0}]
        client = SimpleNamespace(get=AsyncMock(return_value=response))
        with patch("app.integrations.moysklad.stock_current.get_moysklad_http_client", return_value=client):
            self.assertEqual(await fetch_current_values("stock"), {ITEM: Decimal(0)})
        client.get.assert_awaited_once_with(
            "/api/remap/1.2/report/stock/all/current",
            params={"stockType": "stock", "include": "zeroLines"}, timeout=60.0,
        )
        response.raise_for_status.assert_called_once()

    async def test_missing_value_and_duplicate_id_are_rejected(self):
        response = Mock()
        client = SimpleNamespace(get=AsyncMock(return_value=response))
        with patch("app.integrations.moysklad.stock_current.get_moysklad_http_client", return_value=client):
            response.json.return_value = [{"assortmentId": ITEM}]
            with self.assertRaisesRegex(ValueError, "Нет поля"):
                await fetch_current_values("stock")
            response.json.return_value = [{"assortmentId": ITEM, "stock": 0}] * 2
            with self.assertRaisesRegex(ValueError, "Повтор UUID"):
                await fetch_current_values("stock")
