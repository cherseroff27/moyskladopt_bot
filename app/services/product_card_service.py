"""Снимок карточки: права клиента, локальные остатки, подписки, фото и цены."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import logging

from sqlalchemy import select, text

from app.db.database import async_session_factory
from app.integrations.moysklad.product_images import ProductImage, get_product_image
from app.integrations.moysklad.product_prices import ProductPrices, get_product_prices
from app.integrations.product_image_store import known_empty, read_image, save_image
from app.models.stock import StockItem
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import WarehouseStockSyncState
from app.services import production_image_reader
from app.services.purchase_profile_service import CatalogItem, load_catalog
from app.services.stock_subscription_service import (
    get_warehouse_quantities, parse_stock_id, require_active_client, warehouse_snapshot_ready,
)
from app.services.stock_units_service import get_unit_labels


@dataclass(frozen=True)
class WarehouseSnapshot:
    warehouse_code: str
    last_completed_at: datetime | None


@dataclass(frozen=True)
class ProductCard:
    item_id: str
    name: str
    article: str | None
    subscribed: frozenset[str]
    snapshot_ready: bool
    quantities: dict[tuple[str, str], Decimal]
    unit: str | None
    sync_states: tuple[WarehouseSnapshot, ...]
    product: CatalogItem | None
    warehouse_snapshots: dict[str, datetime]
    image: ProductImage | None = None
    prices: ProductPrices | None = None


async def load_product_card(telegram_id: int, item_id: str, *, detailed_stock: bool = False,
                            include_image: bool = True) -> ProductCard:
    item_id = parse_stock_id(item_id)
    async with async_session_factory() as session:
        if detailed_stock:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        client = await require_active_client(session, telegram_id)
        item = await session.scalar(select(StockItem).where(StockItem.moysklad_id == item_id))
        if item is None:
            raise ValueError("Товар больше не найден в каталоге")
        name, article = item.name, item.article
        ready, values, unit, states, product, stamps = False, {}, None, (), None, {}
        if detailed_stock:
            catalog, stamps = await load_catalog(session, item_id=item_id)
            product = catalog.get(item_id)
            if product is None:
                raise ValueError("Товар больше не найден в каталоге")
        else:
            ready = await warehouse_snapshot_ready(session)
            values = await get_warehouse_quantities(session, [item_id]) if ready else {}
            unit = (await get_unit_labels(session, [item_id])).get(item_id)
            states = tuple(WarehouseSnapshot(row.warehouse_code, row.last_completed_at)
                           for row in (await session.scalars(select(WarehouseStockSyncState))).all())
        subscribed = frozenset((await session.scalars(select(StockSubscription.warehouse_code).where(
            StockSubscription.client_id == client.id, StockSubscription.moysklad_id == item_id,
        ))).all())

    # Фото и цены запрашиваются параллельно, после проверки прав и закрытия БД.
    image, prices = await asyncio.gather(_load_card_image(item_id, include_image), get_product_prices(item_id))
    return ProductCard(item_id, name, article, subscribed, ready, values, unit, states,
                       product, stamps, image, prices)


async def _load_card_image(item_id: str, include_image: bool) -> ProductImage | None:
    if production_image_reader.enabled():
        if not include_image:
            return None
        photo = await asyncio.to_thread(production_image_reader.telegram_photo, item_id)
        return ProductImage(photo.content, photo.filename) if photo else None
    image = read_image(item_id) if include_image else None
    if include_image and image is None and not known_empty(item_id):
        image = await get_product_image(item_id)
        if image is not None:
            try:
                save_image(item_id, image)
            except (OSError, ValueError) as exc:
                logging.warning("Локальное фото не записано: товар=%s; ошибка=%s", item_id, type(exc).__name__)
    return image
