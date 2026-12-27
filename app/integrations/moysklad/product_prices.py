"""Read-only, short-lived price snapshot for an authorised product card."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)
API = "https://api.moysklad.ru/api/remap/1.2"
SALE_NAME = "Цена продажи"
SITE_NAME = "Цена САЙТ ЕЦЗ"
PRICE_TTL = 30
ERROR_TTL = 5
CURRENCY_TTL = 3600
LOAD_TIMEOUT = 6


@dataclass(frozen=True)
class ProductPrices:
    sale: Decimal | None = None
    site: Decimal | None = None
    currency: str | None = None
    available: bool = True


UNAVAILABLE = ProductPrices(available=False)
_prices: OrderedDict[tuple[str, str], tuple[float, ProductPrices]] = OrderedDict()
_currencies: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()


def _get(cache, key):
    value = cache.get(key)
    if value is not None:
        if value[0] > time.monotonic():
            cache.move_to_end(key)
            return value[1]
        del cache[key]
    return None


def _put(cache, key, value, ttl, limit):
    cache[key] = (time.monotonic() + ttl, value)
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _entry(rows: list, name: str) -> dict | None:
    matches = [
        row for row in rows
        if isinstance(row, dict) and isinstance(row.get("priceType"), dict)
        and isinstance(row["priceType"].get("name"), str)
        and " ".join(row["priceType"]["name"].split()).casefold() == name.casefold()
    ]
    if len(matches) > 1:
        raise ValueError("Ambiguous price type")
    return matches[0] if matches else None


def _amount(row: dict | None) -> Decimal | None:
    if row is None or row.get("value") is None:
        return None
    value = row["value"]
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError("Invalid price")
    minor = Decimal(str(value))
    if not minor.is_finite() or minor < 0 or minor > 10**18:
        raise ValueError("Invalid price amount")
    amount = (minor / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return amount if amount else None


def _currency_id(row: dict) -> str:
    href = row["currency"]["meta"]["href"]
    prefix = f"{API}/entity/currency/"
    if not isinstance(href, str) or not href.startswith(prefix):
        raise ValueError("Invalid currency link")
    # Only a UUID is accepted. Never send credentials to a supplied URL.
    return str(UUID(href[len(prefix):]))


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _json(client: httpx.AsyncClient, path: str, token: str, **kwargs):
    response = await client.get(
        f"{API}/{path}", headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json;charset=utf-8",
            "Accept-Encoding": "gzip",
        }, **kwargs,
    )
    response.raise_for_status()
    return response.json(parse_float=Decimal)


async def _currency(client: httpx.AsyncClient, currency_id: str, token: str) -> str:
    key = (_token_key(token), currency_id)
    cached = _get(_currencies, key)
    if cached is not None:
        return cached
    row = await _json(client, f"entity/currency/{currency_id}", token)
    if str(UUID(row["id"])) != currency_id:
        raise ValueError("Unexpected currency")
    code = str(row.get("isoCode") or "").upper()
    if not code and str(row.get("code")) in {"643", "810"}:
        code = "RUB"
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError("Unknown currency code")
    code = {"RUB": "₽", "RUR": "₽", "USD": "$", "EUR": "€"}.get(code, code)
    _put(_currencies, key, code, CURRENCY_TTL, 32)
    return code


async def _read_prices(client: httpx.AsyncClient, item_id: str, token: str) -> ProductPrices:
    data = await _json(client, "entity/assortment", token, params={
        "filter": f"id={item_id};archived=true;archived=false",
        "limit": 1, "groupBy": "consignment",
    })
    rows = data["rows"]
    if not isinstance(rows, list) or len(rows) != 1 or str(UUID(rows[0]["id"])) != item_id:
        raise ValueError("Unexpected assortment")
    prices = rows[0].get("salePrices")
    # An absent field is not evidence that the actual sale price is zero.
    if not isinstance(prices, list):
        raise ValueError("Missing salePrices")
    sale_row = _entry(prices, SALE_NAME)
    sale = _amount(sale_row)
    if sale is None:
        return ProductPrices()
    currency_id = _currency_id(sale_row)
    currency = await _currency(client, currency_id, token)
    site = None
    try:
        site_row = _entry(prices, SITE_NAME)
        candidate = _amount(site_row)
        if candidate is not None and candidate < sale and _currency_id(site_row) == currency_id:
            site = candidate
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        # Bad/missing promotional data must not hide a valid regular price.
        pass
    return ProductPrices(sale, site, currency)


async def _fetch(item_id: str, token: str) -> ProductPrices:
    async with httpx.AsyncClient(timeout=LOAD_TIMEOUT, follow_redirects=False) as client:
        return await _read_prices(client, item_id, token)


async def get_product_prices(item_id: str) -> ProductPrices:
    token = settings.moysklad_token
    if not token:
        return UNAVAILABLE
    item_id = str(UUID(item_id))
    key = (_token_key(token), item_id)
    cached = _get(_prices, key)
    if cached is not None:
        return cached
    try:
        result = await asyncio.wait_for(_fetch(item_id, token), timeout=LOAD_TIMEOUT)
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, AttributeError,
            ArithmeticError, RuntimeError) as exc:
        # Never log the request, body, credentials or other price types.
        logger.warning("Цены МойСклад недоступны: товар=%s; ошибка=%s", item_id, type(exc).__name__)
        result = UNAVAILABLE
    _put(_prices, key, result, PRICE_TTL if result.available else ERROR_TTL, 256)
    return result
