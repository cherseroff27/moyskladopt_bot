"""Публичные данные торговых точек: коды main/sample остаются неизменными."""
from dataclasses import dataclass


@dataclass(frozen=True)
class TradingPoint:
    name: str
    address: str
    hours: str


TRADING_POINTS = {
    "main": TradingPoint(
        name="8 Марта, 8",
        address='г. Мелитополь, ул. 8 Марта, д. 8, напротив «Океана мяса»',
        hours="08:00–15:00",
    ),
    "sample": TradingPoint(
        name="Образцовый рынок",
        address="г. Мелитополь, ул. Дарьи Дугиной, павильон Образцового рынка",
        hours="07:00–14:00",
    ),
}
WAREHOUSE_NAMES = {code: point.name for code, point in TRADING_POINTS.items()}
