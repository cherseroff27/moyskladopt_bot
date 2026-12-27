"""Единое представление цен во всех маршрутах карточки Telegram."""
from decimal import Decimal
from html import escape

from app.integrations.moysklad.product_prices import ProductPrices


def _money(amount: Decimal, currency: str) -> str:
    number = f"{amount:,.2f}".replace(",", " ").replace(".", ",")
    if number.endswith(",00"):
        number = number[:-3]
    return f"{number} {escape(currency)}"


def product_price_lines(prices: ProductPrices | None) -> list[str]:
    sale_label = "💰 <b>Цена продажи:</b>"
    if prices is None or not prices.available:
        return [f"{sale_label} временно недоступна"]
    if prices.sale is None:
        return [f"{sale_label} не указана"]
    if not prices.currency:
        return [f"{sale_label} временно недоступна"]
    lines = [f"{sale_label} {_money(prices.sale, prices.currency)}"]
    if prices.site is not None and 0 < prices.site < prices.sale:
        lines.append(f"🏷 <b>Цена САЙТ ЕЦЗ:</b> {_money(prices.site, prices.currency)}")
    return lines
