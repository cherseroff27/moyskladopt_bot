"""Чтение складов и отчёта /report/stock/bystore; HTTP только GET."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from uuid import UUID
from urllib.parse import urlsplit

from app.integrations.moysklad.client import get_moysklad_http_client
from app.integrations.moysklad.stock import MAX_PAGES, PAGE_LIMIT, StockRow, _number
from app.models.stock_warehouse import WAREHOUSE_CODES

STORE_PATH = "/api/remap/1.2/entity/store"
BYSTORE_PATH = "/api/remap/1.2/report/stock/bystore"
EXPECTED_STORE_NAMES = {
    "main": "ОСНОВНОЙ склад",
    "sample": "Образцовый 2 ФЕНИКС",
}

@dataclass(frozen=True)
class Store:
    id: str
    name: str
    archived: bool


@dataclass(frozen=True)
class WarehouseQuantity:
    moysklad_id: str
    warehouse_code: str
    stock: Decimal
    reserve: Decimal

    @property
    def free_on_hand(self) -> Decimal:
        return max(self.stock - self.reserve, Decimal(0))


def normalized_uuid(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"Неверный UUID: {value!r}") from exc


def id_from_meta(value: object, *, entity: str) -> str:
    if not isinstance(value, dict) or not isinstance(value.get("href"), str):
        raise ValueError(f"В отчёте отсутствует meta.href для {entity}")
    href = value["href"]
    path = urlsplit(href).path.rstrip("/")
    if f"/entity/{entity}/" not in path:
        raise ValueError(f"Неверный путь {entity} в meta.href")
    return normalized_uuid(path.rsplit("/", 1)[-1])


def item_id_from_row(raw: dict) -> str:
    value = raw.get("assortmentId") or raw.get("id")
    if value is not None:
        return normalized_uuid(value)
    meta = raw.get("meta")
    if not isinstance(meta, dict) or not isinstance(meta.get("href"), str):
        raise ValueError("В строке нет UUID товара")
    path = urlsplit(meta["href"]).path.rstrip("/")
    if "/entity/" not in path:
        raise ValueError("Неверная meta.href товара")
    return normalized_uuid(path.rsplit("/", 1)[-1])


async def fetch_pages(path: str, *, params: dict | None = None) -> list[dict]:
    """Полная выдача с контролем meta.size, ошибок и повторяющихся страниц."""
    http = get_moysklad_http_client()
    result: list[dict] = []
    expected_size: int | None = None
    offset = 0
    for _ in range(MAX_PAGES):
        response = await http.get(path, params={**(params or {}), "limit": PAGE_LIMIT, "offset": offset}, timeout=45.0)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
            raise ValueError("МойСклад: некорректный формат ответа")
        rows = payload["rows"]
        if len(rows) > PAGE_LIMIT or not all(isinstance(row, dict) for row in rows):
            raise ValueError("МойСклад: некорректные строки отчёта")
        meta = payload.get("meta")
        if not isinstance(meta, dict) or isinstance(meta.get("size"), bool) or not isinstance(meta.get("size"), int):
            raise ValueError("МойСклад: отсутствует meta.size")
        size = meta["size"]
        if size < 0 or (expected_size is not None and size != expected_size):
            raise ValueError("МойСклад: размер отчёта изменился при загрузке")
        expected_size = size
        result.extend(rows)
        offset += len(rows)
        if offset == size:
            return result
        if offset > size or not rows:
            raise ValueError("МойСклад: неполный отчёт")
    raise ValueError("МойСклад: превышен лимит страниц")


async def fetch_stores() -> list[Store]:
    rows = await fetch_pages(STORE_PATH)
    result = []
    seen = set()
    for raw in rows:
        store_id = normalized_uuid(raw.get("id"))
        name = raw.get("name")
        archived = raw.get("archived", False)
        if not isinstance(name, str) or not name.strip() or not isinstance(archived, bool):
            raise ValueError("МойСклад: некорректный склад")
        if store_id in seen:
            raise ValueError("МойСклад: повтор склада в справочнике")
        seen.add(store_id)
        result.append(Store(store_id, name.strip(), archived))
    return result


def validate_store_mapping(stores: list[Store], mapping: dict[str, str]) -> dict[str, str]:
    if set(mapping) != set(WAREHOUSE_CODES):
        raise ValueError("Необходимо указать оба склада: main и sample")
    ids = {code: normalized_uuid(value) for code, value in mapping.items()}
    if len(set(ids.values())) != len(ids):
        raise ValueError("Основной и Образцовый не могут иметь одинаковый UUID")
    by_id = {s.id: s for s in stores}
    for code, store_id in ids.items():
        store = by_id.get(store_id)
        if store is None:
            raise ValueError(f"Выбранный склад {code} отсутствует в справочнике")
        if store.archived:
            raise ValueError(f"Склад {store.name} архивирован")
        if store.name.casefold() != EXPECTED_STORE_NAMES[code].casefold():
            raise ValueError(
                f"UUID для {code} относится к '{store.name}', а ожидался '{EXPECTED_STORE_NAMES[code]}'. "
                "Не продолжаем, чтобы не перепутать склады."
            )
    return ids


def parse_by_store_rows(rows: list[dict], mapping: dict[str, str], *, catalog_ids: set[str]) -> list[WarehouseQuantity]:
    store_to_code = {id_: code for code, id_ in mapping.items()}
    output = []
    seen_products = set()
    seen_pairs = set()
    for raw in rows:
        product_id = item_id_from_row(raw)
        if product_id in seen_products:
            raise ValueError("В отчёте по складам один товар встречается дважды: проверьте группировку API")
        seen_products.add(product_id)
        if product_id not in catalog_ids:
            raise ValueError("МойСклад изменил каталог во время загрузки; повторите синхронизацию")
        per_store = raw.get("stockByStore")
        if not isinstance(per_store, list):
            raise ValueError("Отчёт не содержит stockByStore")
        for part in per_store:
            if not isinstance(part, dict):
                raise ValueError("Некорректная запись склада")
            store_id = id_from_meta(part.get("meta"), entity="store")
            code = store_to_code.get(store_id)
            if code is None:
                continue
            pair = (product_id, code)
            if pair in seen_pairs:
                raise ValueError("Дубликат сочетания товар/склад в отчёте")
            seen_pairs.add(pair)
            output.append(WarehouseQuantity(product_id, code, _number(part.get("stock"), "stock"), _number(part.get("reserve"), "reserve")))
    if not rows:
        raise ValueError("Отчёт по складам пуст при непустом каталоге")
    seen_codes = {item.warehouse_code for item in output}
    if seen_codes != set(mapping):
        missing = sorted(set(mapping) - seen_codes)
        raise ValueError(
            f"В отчёте нет ни одной строки для выбранных складов {missing}. "
            "Чтобы не обнулить остатки из-за ошибки формата, снимок отклонён."
        )
    return output


async def fetch_warehouse_quantities(mapping: dict[str, str], *, catalog_ids: set[str]) -> list[WarehouseQuantity]:
    rows = await fetch_pages(BYSTORE_PATH, params={"stockMode": "all", "groupBy": "variant"})
    return parse_by_store_rows(rows, mapping, catalog_ids=catalog_ids)


async def fetch_balanced_warehouse_snapshot(
    mapping: dict[str, str], catalog: list[StockRow],
) -> tuple[list[StockRow], list[WarehouseQuantity], int]:
    """Reconcile a non-archived zero-total item visible only in the by-store report.

    Never discard an unmatched row carrying stock. Validate *all* stores and
    read the item's own entity before adding its zero aggregate. Other report
    disagreements still abort before either database snapshot is written.
    """
    rows = await fetch_pages(BYSTORE_PATH, params={"stockMode": "all", "groupBy": "variant"})
    known = {item.moysklad_id for item in catalog}
    extra = [row for row in rows if item_id_from_row(row) not in known]
    if len(extra) > 10:
        raise ValueError(f"В складском отчёте {len(extra)} позиций вне общего; снимок отклонён")
    additions: list[StockRow] = []
    for row in extra:
        item_id = item_id_from_row(row)
        meta = row.get("meta")
        kind = meta.get("type") if isinstance(meta, dict) else None
        if kind not in {"product", "variant", "bundle"} or id_from_meta(meta, entity=kind) != item_id:
            raise ValueError("Несовпадающий тип или UUID товара в двух отчётах; снимок отклонён")
        per_store = row.get("stockByStore")
        if not isinstance(per_store, list) or not per_store:
            raise ValueError("Нет складских строк для товара вне общего отчёта; снимок отклонён")
        seen_stores: set[str] = set()
        stock = reserve = Decimal(0)
        has_physical_stock = False
        for part in per_store:
            if not isinstance(part, dict):
                raise ValueError("Некорректная складская строка; снимок отклонён")
            store_id = id_from_meta(part.get("meta"), entity="store")
            if store_id in seen_stores:
                raise ValueError("Дублирующий склад для товара вне общего отчёта; снимок отклонён")
            seen_stores.add(store_id)
            quantity = _number(part.get("stock"), "stock")
            stock += quantity
            reserve += _number(part.get("reserve"), "reserve")
            has_physical_stock |= quantity != 0
        if not has_physical_stock or stock != 0 or reserve != 0:
            raise ValueError(
                f"Для {item_id} сумма всех складов: stock={stock}, reserve={reserve}; "
                "восстановить нулевой общий остаток нельзя, снимок отклонён"
            )
        response = await get_moysklad_http_client().get(
            f"/api/remap/1.2/entity/{kind}/{item_id}", timeout=20.0,
        )
        response.raise_for_status()
        item = response.json()
        if (not isinstance(item, dict) or normalized_uuid(item.get("id")) != item_id
                or item.get("archived") is not False):
            raise ValueError("Карточка товара не подтверждена или архивирована; снимок отклонён")
        name, article = item.get("name"), item.get("article")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 512:
            raise ValueError("Некорректное название товара вне общего отчёта; снимок отклонён")
        if article is not None and (not isinstance(article, str) or len(article.strip()) > 150):
            raise ValueError("Некорректный артикул товара вне общего отчёта; снимок отклонён")
        additions.append(StockRow(item_id, name.strip(), Decimal(0), Decimal(0),
                                  article.strip() or None if isinstance(article, str) else None))
    merged = [*catalog, *additions]
    quantities = parse_by_store_rows(rows, mapping, catalog_ids={item.moysklad_id for item in merged})
    return merged, quantities, len(additions)
