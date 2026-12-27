"""Price API tests use only a local mock transport; no real API or DB."""
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx

from app.integrations.moysklad import product_prices as prices

ITEM = str(UUID(int=8101))
CURRENCY = str(UUID(int=8102))
OTHER = str(UUID(int=8103))
TOKEN = "test-token-only"


def entry(name, value, currency=CURRENCY):
    return {"value": value, "priceType": {"name": name},
            "currency": {"meta": {"href": f"{prices.API}/entity/currency/{currency}"}}}


class PriceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        prices._prices.clear()
        prices._currencies.clear()
        self.addCleanup(prices._prices.clear)
        self.addCleanup(prices._currencies.clear)

    async def read(self, sale_prices, *, product_id=ITEM, currency_id=CURRENCY, currency_code="RUB"):
        self.calls = []

        def handler(request):
            self.calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.host, "api.moysklad.ru")
            self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
            if request.url.path.endswith("/entity/assortment"):
                self.assertIn(f"id={ITEM}", request.url.params["filter"])
                return httpx.Response(200, json={"rows": [
                    {"id": product_id, "salePrices": sale_prices, "buyPrice": {"value": 500}}]})
            self.assertTrue(request.url.path.endswith(f"/entity/currency/{CURRENCY}"))
            return httpx.Response(200, json={"id": currency_id, "isoCode": currency_code})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await prices._read_prices(client, ITEM, TOKEN)

    async def test_both_price_types_and_minor_units(self):
        result = await self.read([entry("ОПТ", 9000), entry(prices.SITE_NAME, 110000),
                                  entry(prices.SALE_NAME, 123450)])
        self.assertEqual(result, prices.ProductPrices(Decimal("1234.50"), Decimal("1100"), "₽"))
        self.assertEqual(len(self.calls), 2)

    async def test_discount_must_be_positive_lower_and_same_currency(self):
        regular = entry(prices.SALE_NAME, 10000)
        for site in ([], [entry(prices.SITE_NAME, 0)], [entry(prices.SITE_NAME, None)],
                     [entry(prices.SITE_NAME, 10000)], [entry(prices.SITE_NAME, 11000)],
                     [entry(prices.SITE_NAME, 5000, OTHER)], [entry(prices.SITE_NAME, "invalid")],
                     [entry(prices.SITE_NAME, 9999.9)]):
            with self.subTest(site=site):
                result = await self.read([regular, *site])
                self.assertEqual(result, prices.ProductPrices(Decimal("100"), None, "₽"))

    async def test_missing_or_zero_regular_price_has_no_promotion(self):
        for rows in ([entry(prices.SITE_NAME, 50)], [entry(prices.SALE_NAME, 0)],
                     [entry(prices.SALE_NAME, None)]):
            result = await self.read(rows)
            self.assertEqual(result, prices.ProductPrices())
            self.assertEqual(len(self.calls), 1)

    async def test_unknown_payload_or_product_is_not_used(self):
        for data, item_id in ((None, ITEM), ([], OTHER),
                              ([entry(prices.SALE_NAME, -1)], ITEM)):
            with self.subTest(data=data), self.assertRaises(ValueError):
                await self.read(data, product_id=item_id)

    async def test_credentials_not_sent_to_supplied_currency_url(self):
        row = entry(prices.SALE_NAME, 150)
        row["currency"]["meta"]["href"] = "https://example.org/currency/" + CURRENCY
        with self.assertRaises(ValueError):
            await self.read([row])
        self.assertEqual(len(self.calls), 1)

    async def test_currency_is_not_assumed_to_be_rubles(self):
        result = await self.read([entry(prices.SALE_NAME, 150)], currency_code="EUR")
        self.assertEqual(result.currency, "€")

    async def test_product_cache_expires_and_failure_never_returns_stale_price(self):
        first = prices.ProductPrices(Decimal(15), None, "₽")
        second = prices.ProductPrices(Decimal(17), None, "₽")
        fetch = AsyncMock(side_effect=[first, httpx.ConnectTimeout("injected"), second])
        with patch.object(prices.settings, "moysklad_token", TOKEN), patch.object(prices, "_fetch", fetch), \
                patch.object(prices.time, "monotonic", return_value=100) as clock:
            self.assertEqual(await prices.get_product_prices(ITEM), first)
            self.assertEqual(await prices.get_product_prices(ITEM), first)
            fetch.assert_awaited_once()
            clock.return_value = 131
            with self.assertLogs(prices.logger, "WARNING"):
                self.assertEqual(await prices.get_product_prices(ITEM), prices.UNAVAILABLE)
            self.assertEqual(await prices.get_product_prices(ITEM), prices.UNAVAILABLE)
            clock.return_value = 137
            self.assertEqual(await prices.get_product_prices(ITEM), second)
            self.assertEqual(fetch.await_count, 3)

    async def test_no_token_means_no_network(self):
        with patch.object(prices.settings, "moysklad_token", None), \
                patch.object(prices, "_fetch", AsyncMock()) as fetch:
            self.assertEqual(await prices.get_product_prices(ITEM), prices.UNAVAILABLE)
            fetch.assert_not_awaited()
