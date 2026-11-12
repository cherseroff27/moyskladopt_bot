"""Чтение полного отчёта остатков МойСклад; только GET, без побочных эффектов."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from uuid import UUID

from app.integrations.moysklad.client import get_moysklad_http_client

STOCK_PATH = "/api/remap/1.2/report/stock/all"
PAGE_LIMIT = 1000
MAX_PAGES = 100


@dataclass(frozen=True)
class StockRow:
    moysklad_id: str
    name: str
    stock: Decimal
    reserve: Decimal
    article: str | None = None

    @property
    def free_on_hand(self) -> Decimal:
        """Физически свободно: не включаем товары в ожидании."""
        return max(self.stock - self.reserve, Decimal("0"))


def _number(value: object, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"МойСклад: отсутствует числовое поле {field}")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"МойСклад: неверное значение {field}: {value!r}") from exc
    if not number.is_finite():
        raise ValueError(f"МойСклад: недопустимое значение {field}")
    return number


def parse_stock_row(raw: object) -> StockRow:
    if not isinstance(raw, dict):
        raise ValueError("МойСклад: строка отчёта должна быть объектом")
    raw_id = raw.get("assortmentId") or raw.get("id")
    if raw_id is None:
        item_meta = raw.get("meta")
        if not isinstance(item_meta, dict):
            raise ValueError("МойСклад: в строке нет meta товара")
        href = item_meta.get("href")
        if not isinstance(href, str):
            raise ValueError("МойСклад: в строке нет UUID товара")
        path = urlsplit(href).path.rstrip("/")
        raw_id = path.rsplit("/", 1)[-1]
    try:
        product_id = str(UUID(str(raw_id)))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"МойСклад: некорректный UUID товара: {raw_id!r}") from exc

    name = raw.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"МойСклад: не указано название товара {product_id}")
    name = name.strip()
    if len(name) > 512:
        raise ValueError(f"МойСклад: слишком длинное название товара {product_id}")
    article = raw.get("article")
    if article is not None and not isinstance(article, str):
        raise ValueError("МойСклад: некорректный артикул")
    article = article.strip() or None if isinstance(article, str) else None
    if article and len(article) > 150:
        raise ValueError("МойСклад: артикул длиннее 150 символов")

    return StockRow(
        moysklad_id=product_id,
        name=name,
        article=article,
        stock=_number(raw.get("stock"), "stock"),
        reserve=_number(raw.get("reserve"), "reserve"),
    )


async def fetch_full_stock(*, limit: int = PAGE_LIMIT) -> list[StockRow]:
    """Забирает весь отчёт. При ошибке хоть одной страницы ничего не возвращает.

    stockMode=all означает, что запрос не отбрасывает нулевые остатки.
    Проверка meta.size не позволяет принять обрезанный отчёт за полный.
    """
    if not 1 <= limit <= PAGE_LIMIT:
        raise ValueError("limit должен быть в диапазоне 1..1000")

    client = get_moysklad_http_client()
    result: list[StockRow] = []
    known_ids: set[str] = set()
    offset = 0
    expected_size: int | None = None

    for _ in range(MAX_PAGES):
        response = await client.get(
            STOCK_PATH,
            params={"stockMode": "all", "limit": limit, "offset": offset},
            timeout=45.0,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise ValueError("МойСклад вернул неизвестную структуру отчёта остатков")
        rows = payload["rows"]
        if len(rows) > limit:
            raise ValueError("В одной странице больше записей, чем запрошено")

        meta = payload.get("meta") or {}
        if not isinstance(meta, dict):
            raise ValueError("МойСклад: некорректное meta отчёта")
        raw_size = meta.get("size")
        if raw_size is not None:
            if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
                raise ValueError("МойСклад: некорректное meta.size")
            if expected_size is None:
                expected_size = raw_size
            elif expected_size != raw_size:
                raise ValueError("Число позиций изменилось во время загрузки; повторите позже")
        elif expected_size is not None:
            raise ValueError("МойСклад: пропало meta.size в следующей странице")

        if not rows and expected_size is not None and offset < expected_size:
            raise ValueError("МойСклад: неполная страница отчёта")
        for raw in rows:
            row = parse_stock_row(raw)
            if row.moysklad_id in known_ids:
                raise ValueError("МойСклад: одинаковый UUID на разных строках отчёта")
            known_ids.add(row.moysklad_id)
            result.append(row)
        offset += len(rows)

        if expected_size is not None:
            if offset > expected_size:
                raise ValueError("МойСклад: количество строк превысило meta.size")
            if offset == expected_size:
                break
        elif len(rows) < limit:
            break
        if not rows:
            break
    else:
        raise ValueError("Достигнут лимит страниц отчёта; снимок неполный")

    if not result:
        raise ValueError("Отчёт остатков пустой: снимок не сохраняется для безопасности")
    if expected_size is not None and len(result) != expected_size:
        raise ValueError("Скачано не всё количество строк отчёта")
    return result
