"""Сводные продажи по UUID ассортимента для предпросмотра рекомендаций."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

import httpx

from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.purchase_history import _pages, reference_identity
from app.integrations.moysklad.stock import _number

PROFIT_PATH = "/api/remap/1.2/report/profit"
ASSORTMENT_TYPES = ("product", "variant", "bundle", "consignment", "service")


@dataclass(frozen=True)
class SalesQuantity:
    sold: Decimal = Decimal(0)
    returned: Decimal = Decimal(0)

    @property
    def net(self) -> Decimal:
        return self.sold - self.returned


def parse_profit_report(rows: list[dict]) -> dict[str, SalesQuantity]:
    quantities = {}
    for row in rows:
        _, item_id = reference_identity(row.get("assortment"), expected_types=ASSORTMENT_TYPES)
        if item_id in quantities:
            raise ValueError("МойСклад вернул повторяющийся UUID в отчёте о продажах")
        quantities[item_id] = SalesQuantity(
            _number(row.get("sellQuantity"), "sellQuantity"),
            _number(row.get("returnQuantity"), "returnQuantity"),
        )
    return quantities


async def fetch_catalog_sales(start_msk: datetime, end_msk: datetime) -> dict[str, SalesQuantity]:
    params = {"momentFrom": f"{start_msk:%Y-%m-%d %H:%M:%S}",
              "momentTo": f"{end_msk:%Y-%m-%d %H:%M:%S}"}
    try:
        reports = []
        for grouping in ("byvariant", "byproduct"):
            rows = await _pages(f"{PROFIT_PATH}/{grouping}", params, max_rows=20000, page_size=1000)
            reports.append(parse_profit_report(rows))
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(
            f"МойСклад вернул HTTP {exc.response.status_code} для отчёта «Прибыльность». "
            "Проверьте доступ учётной записи к отчёту."
        ) from exc
    except httpx.RequestError as exc:
        raise RuntimeError("Не удалось загрузить отчёт «Прибыльность» из МоегоСклада.") from exc
    finally:
        await close_moysklad_http_client()

    by_variant, by_product = reports
    # Для одного UUID используем одну строку: агрегаты двух отчётов пересекаются.
    return {**by_product, **by_variant}
