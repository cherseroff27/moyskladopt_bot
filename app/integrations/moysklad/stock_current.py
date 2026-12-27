"""Read and validate the compact current stock report without writing to MoySklad."""
from decimal import Decimal
from uuid import UUID

from app.integrations.moysklad.client import get_moysklad_http_client
from app.integrations.moysklad.stock import _number

CURRENT_PATH = "/api/remap/1.2/report/stock/all/current"


async def fetch_current_values(stock_type: str) -> dict[str, Decimal]:
    if stock_type not in {"stock", "reserve"}:
        raise ValueError("Неподдерживаемый тип краткого отчёта")
    response = await get_moysklad_http_client().get(
        CURRENT_PATH, params={"stockType": stock_type, "include": "zeroLines"}, timeout=60.0,
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50000:
        raise ValueError("Некорректный краткий отчёт МойСклад")
    values = {}
    for row in rows:
        if not isinstance(row, dict) or stock_type not in row:
            raise ValueError(f"Нет поля {stock_type} в кратком отчёте")
        try:
            uid = str(UUID(str(row.get("assortmentId"))))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Нет UUID товара в кратком отчёте") from exc
        if uid in values:
            raise ValueError("Повтор UUID в кратком отчёте")
        values[uid] = _number(row[stock_type], stock_type)
    return values
