"""Загрузка единиц измерения из справочников МойСклад, без догадок по названию товара.

Обновление запускается отдельно от складского worker. Частые опросы для единиц
не нужны: МойСклад редко меняет базовые единицы. Запись только в локальную БД.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID
from urllib.parse import urlsplit

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.moysklad.stock_warehouse import fetch_pages
from app.models.stock import StockItem
from app.models.stock_unit import StockUnit

UOM_PATH = "/api/remap/1.2/entity/uom"
PRODUCT_PATH = "/api/remap/1.2/entity/product"
BUNDLE_PATH = "/api/remap/1.2/entity/bundle"
VARIANT_PATH = "/api/remap/1.2/entity/variant"


def _uuid(value) -> str:
    return str(UUID(str(value)))


def _meta_uuid(value) -> str | None:
    if not isinstance(value, dict):
        return None
    nested = value.get("meta")
    if isinstance(nested, dict):
        value = nested
    if isinstance(value.get("id"), str):
        try:
            return _uuid(value["id"])
        except (ValueError, TypeError, AttributeError):
            return None
    href = value.get("href")
    if not isinstance(href, str):
        return None
    try:
        return _uuid(urlsplit(href).path.rstrip("/").rsplit("/", 1)[-1])
    except (ValueError, TypeError, AttributeError):
        return None


def _clean_label(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    label = " ".join(value.split())
    if not label or len(label) > 60 or any(ord(c) < 32 for c in label):
        return None
    return label


def _unit_reference(item: dict) -> str | None:
    unit = item.get("uom")
    return _meta_uuid(unit) if isinstance(unit, dict) else None


@dataclass(frozen=True)
class UnitScan:
    labels: dict[str, str]
    scanned: int
    uoms: int


async def fetch_unit_labels(*, fetcher=None) -> UnitScan:
    """Никаких POST: читаем справочники единиц, товаров, комплектов и модификаций.

    Для модификации без собственной uom используем uom родительского товара,
    но только если связь с родителем явно присутствует в ответе API.
    """
    # Local callers retain the original fetcher. Production supplies its bounded GET-only client.
    fetcher = fetch_pages if fetcher is None else fetcher
    uom_rows = await fetcher(UOM_PATH)
    uoms: dict[str, str] = {}
    for row in uom_rows:
        unit_id = _uuid(row.get("id"))
        name = _clean_label(row.get("name"))
        if name:
            uoms[unit_id] = name
    if not uoms:
        raise ValueError("МойСклад не вернул распознаваемых единиц измерения")

    product_rows = await fetcher(PRODUCT_PATH)
    bundle_rows = await fetcher(BUNDLE_PATH)
    variant_rows = await fetcher(VARIANT_PATH)
    labels: dict[str, str] = {}
    parent_uom: dict[str, str] = {}
    for row in product_rows:
        item_id = _uuid(row.get("id"))
        uid = _unit_reference(row)
        if uid and uid in uoms:
            parent_uom[item_id] = uoms[uid]
            labels[item_id] = uoms[uid]
    for row in bundle_rows:
        item_id = _uuid(row.get("id"))
        uid = _unit_reference(row)
        if uid and uid in uoms:
            labels[item_id] = uoms[uid]
    for row in variant_rows:
        item_id = _uuid(row.get("id"))
        uid = _unit_reference(row)
        if uid and uid in uoms:
            labels[item_id] = uoms[uid]
        else:
            parent_id = _meta_uuid(row.get("product"))
            if parent_id in parent_uom:
                labels[item_id] = parent_uom[parent_id]
    if not labels:
        raise ValueError("Не найдено ни одной единицы измерения товара в справочниках API")
    return UnitScan(labels=labels, scanned=len(product_rows) + len(bundle_rows) + len(variant_rows), uoms=len(uoms))


async def sync_unit_labels(session: AsyncSession, labels: dict[str, str], *, apply: bool) -> tuple[int, int]:
    """Обновляет ТОЛЬКО те позиции, которые уже есть в локальном stock_items.

    Вызывать внутри session.begin(). Отсутствующие метаданные не трактуем как
    «штуки» и не стираем имеющиеся корректные единицы.
    """
    if not labels:
        raise ValueError("Пустой список единиц измерения")
    known = set((await session.scalars(select(StockItem.moysklad_id))).all())
    relevant = {key: label for key, label in labels.items() if key in known and _clean_label(label)}
    if not relevant:
        raise ValueError("Ни одна единица измерения не соответствует локальному каталогу")
    if apply:
        now = datetime.now(timezone.utc)
        for item_id, unit in relevant.items():
            stmt = insert(StockUnit).values(moysklad_id=item_id, unit_name=unit, updated_at=now)
            stmt = stmt.on_conflict_do_update(
                index_elements=[StockUnit.moysklad_id],
                set_={"unit_name": stmt.excluded.unit_name, "updated_at": now},
            )
            await session.execute(stmt)
    return len(relevant), len(labels) - len(relevant)


async def get_unit_labels(session: AsyncSession, product_ids: list[str]) -> dict[str, str]:
    if not product_ids:
        return {}
    # До первой установки таблицы A2 интерфейс остаётся работоспособным.
    exists = await session.scalar(text("SELECT to_regclass('public.stock_product_units')"))
    if exists is None:
        return {}
    rows = (await session.scalars(select(StockUnit).where(StockUnit.moysklad_id.in_(product_ids)))).all()
    return {row.moysklad_id: row.unit_name for row in rows}


def format_stock_unit(unit_name: str | None) -> str:
    return unit_name or "ед. учёта"
