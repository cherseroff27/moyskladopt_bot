"""Профиль закупок и объяснимый подбор по локальной истории и каталогу."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.purchase_history import PurchaseHistoryLine, PurchaseHistorySyncState
from app.models.stock import StockItem
from app.models.stock_unit import StockUnit
from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockItem, WarehouseStockSyncState
from app.services.business_catalog import Category, categories_for_business, product_category
from app.services.purchase_history_service import MSK, period_bounds

WINDOWS = (30, 90, 180)
REGULAR_CLIENT_DAYS = 4
REGULAR_ITEM_DAYS = 2
ZERO = Decimal(0)


class PurchaseProfileAccessError(RuntimeError):
    """Профиль запрошен для неактивного или отсутствующего клиента."""


@dataclass(frozen=True)
class HistoryLine:
    item_id: str
    assortment_type: str
    document_id: str
    source_kind: str
    quantity: Decimal
    moment_msk: datetime


@dataclass(frozen=True)
class WindowCoverage:
    days: int
    covered: int


@dataclass
class PurchaseStats:
    documents: set[str] = field(default_factory=set)
    purchase_days: set[date] = field(default_factory=set)
    shipped: Decimal = ZERO
    returned: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.shipped - self.returned

    @property
    def median_gap_days(self) -> int | float | None:
        days = sorted(self.purchase_days)
        if len(days) < 2:
            return None
        return median((later - earlier).days for earlier, later in zip(days, days[1:]))


@dataclass(frozen=True)
class ItemHistory:
    item_id: str
    assortment_type: str
    windows: dict[int, PurchaseStats]

    @property
    def last_purchase(self) -> date | None:
        return max(self.windows[180].purchase_days, default=None)

    @property
    def has_net_purchase(self) -> bool:
        return any(stats.net > 0 for stats in self.windows.values())

    @property
    def history_rank(self) -> tuple[int, int, int, str, str]:
        # Каждое недавнее посещение считается с большим весом один раз.
        d30, d90, d180 = (len(self.windows[days].purchase_days) for days in WINDOWS)
        return (-int(d180 >= REGULAR_ITEM_DAYS), -(d30 + d90 + d180),
                -(self.last_purchase.toordinal() if self.last_purchase else 0),
                self.item_id, self.assortment_type)


@dataclass
class CatalogItem:
    item_id: str
    name: str
    unit: str | None
    stocks: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class Recommendation:
    product: CatalogItem
    reason: str
    source: str


@dataclass(frozen=True)
class PurchaseProfile:
    business_type: str | None
    mode: str
    snapshot_status: str
    snapshot_period: tuple[date, date] | None
    coverage: tuple[WindowCoverage, ...]
    purchase_days_90: int
    categories: tuple[str, ...]
    history: tuple[ItemHistory, ...]
    recommendations: tuple[Recommendation, ...]
    catalog: dict[str, CatalogItem]
    warehouse_snapshots: dict[str, datetime]


def summarize_history(lines: list[HistoryLine], today: date) -> tuple[ItemHistory, ...]:
    starts = {days: period_bounds(days, today=today)[0].date() for days in WINDOWS}
    groups: dict[tuple[str, str], ItemHistory] = {}
    for line in lines:
        day = line.moment_msk.date()
        if not starts[180] <= day <= today:
            continue
        key = line.item_id, line.assortment_type
        if key not in groups:
            groups[key] = ItemHistory(*key, {days: PurchaseStats() for days in WINDOWS})
        for days, stats in groups[key].windows.items():
            if day < starts[days]:
                continue
            if line.source_kind == "demand":
                stats.shipped += line.quantity
                stats.documents.add(line.document_id)
                stats.purchase_days.add(day)
            else:
                stats.returned -= line.quantity
    return tuple(sorted(groups.values(), key=lambda row: row.history_rank))


def window_coverage(period: tuple[date, date] | None, today: date) -> tuple[WindowCoverage, ...]:
    coverage = []
    for days in WINDOWS:
        start, end = period_bounds(days, today=today)
        covered = max(0, (min(period[1], end.date()) - max(period[0], start.date())).days) if period else 0
        coverage.append(WindowCoverage(days, covered))
    return tuple(coverage)


def history_reason(history: ItemHistory) -> str:
    for days in WINDOWS:
        stats = history.windows[days]
        if stats.net > 0 and len(stats.purchase_days) >= REGULAR_ITEM_DAYS:
            return (f"Регулярная закупка за последние {days} дн. "
                    f"Дней с отгрузками — {len(stats.purchase_days)}, отгрузок — {len(stats.documents)}")
    days = next(days for days in WINDOWS if history.windows[days].net > 0)
    stats = history.windows[days]
    return (f"Есть закупки за последние {days} дн. "
            f"Дней с отгрузками — {len(stats.purchase_days)}, отгрузок — {len(stats.documents)}")


def business_recommendations(
    catalog: dict[str, CatalogItem], categories: tuple[Category, ...], excluded: set[str], limit: int,
) -> list[Recommendation]:
    buckets: dict[Category, tuple[deque[CatalogItem], deque[CatalogItem]]] = {
        category: (deque(), deque()) for category in categories
    }
    for product in sorted(catalog.values(), key=lambda item: (item.name.casefold(), item.item_id)):
        if not product.stocks or product.item_id in excluded:
            continue
        category = product_category(product.name)
        if category in buckets:
            stock_tier = 0 if any(quantity > 0 for quantity in product.stocks.values()) else 1
            buckets[category][stock_tier].append(product)
    results = []
    for stock_tier in (0, 1):
        remaining = {category: queues[stock_tier] for category, queues in buckets.items() if queues[stock_tier]}
        while remaining and len(results) < limit:
            for category, items in tuple(remaining.items()):
                results.append(Recommendation(items.popleft(), f"Для вашего вида бизнеса · {category.name}", "business"))
                if not items:
                    del remaining[category]
                if len(results) == limit:
                    return results
    return results


def build_profile(
    *, today: date, business_type: str | None, snapshot_status: str,
    snapshot_period: tuple[date, date] | None, lines: list[HistoryLine],
    catalog: dict[str, CatalogItem], warehouse_snapshots: dict[str, datetime], limit: int,
) -> PurchaseProfile:
    if not 1 <= limit <= 50:
        raise ValueError("Лимит товаров должен составлять 1–50")
    history = summarize_history(lines, today)
    eligible = [row for row in history if row.has_net_purchase]
    recent = [row.windows[90] for row in eligible if row.windows[90].net > 0]
    active_days = {day for stats in recent for day in stats.purchase_days}
    regular = len(active_days) >= REGULAR_CLIENT_DAYS and any(
        len(stats.purchase_days) >= REGULAR_ITEM_DAYS for stats in recent
    )
    mode = "history" if regular else "mixed" if eligible else "business"
    categories = categories_for_business(business_type)
    recommendations = []
    selected = set()
    for row in eligible:
        product = catalog.get(row.item_id)
        if product is None or not product.stocks or product.item_id in selected:
            continue
        selected.add(product.item_id)
        recommendations.append(Recommendation(product, history_reason(row), "history"))
        if len(recommendations) == limit:
            break

    if mode == "mixed" and categories:
        # При короткой истории оставляем место для проверки правил по виду бизнеса.
        history_limit = (limit + 1) // 2
        suggested = business_recommendations(catalog, categories, {row.item_id for row in history},
                                             max(0, limit - min(history_limit, len(recommendations))))
        recommendations = (recommendations[:history_limit] + suggested + recommendations[history_limit:])[:limit]
    elif mode == "business" and categories:
        recommendations = business_recommendations(catalog, categories, {row.item_id for row in history}, limit)
    return PurchaseProfile(
        business_type, mode, snapshot_status, snapshot_period, window_coverage(snapshot_period, today),
        len(active_days), tuple(category.name for category in categories), history,
        tuple(recommendations), catalog, warehouse_snapshots,
    )


async def load_catalog(
    session: AsyncSession, *, item_id: str | None = None,
) -> tuple[dict[str, CatalogItem], dict[str, datetime]]:
    states = (await session.scalars(select(WarehouseStockSyncState))).all()
    stamps = {row.warehouse_code: row.last_completed_at for row in states
              if row.warehouse_code in WAREHOUSE_CODES and row.completed_runs > 0 and row.last_completed_at}
    query = (
        select(StockItem.moysklad_id, StockItem.name, StockUnit.unit_name,
               WarehouseStockItem.warehouse_code, WarehouseStockItem.free_on_hand, WarehouseStockItem.last_seen_at)
        .outerjoin(StockUnit, StockUnit.moysklad_id == StockItem.moysklad_id)
        .outerjoin(WarehouseStockItem, WarehouseStockItem.moysklad_id == StockItem.moysklad_id)
    )
    if item_id is not None:
        query = query.where(StockItem.moysklad_id == item_id)
    rows = (await session.execute(query)).all()
    catalog: dict[str, CatalogItem] = {}
    for item_id, name, unit, code, stock, last_seen in rows:
        if item_id not in catalog:
            catalog[item_id] = CatalogItem(item_id, name, unit)
        if code in stamps and last_seen >= stamps[code]:
            catalog[item_id].stocks[code] = stock
    return catalog, stamps


async def load_purchase_profile(
    session: AsyncSession, client_id: int, *, today: date | None = None, limit: int = 10,
    catalog_snapshot: tuple[dict[str, CatalogItem], dict[str, datetime]] | None = None,
) -> PurchaseProfile:
    """Читаем историю только для активного клиента и его текущей привязки."""
    if client_id <= 0:
        raise ValueError("Некорректный ID клиента")
    today = today or datetime.now(MSK).date()
    start, end = period_bounds(180, today=today)
    state = PurchaseHistorySyncState
    line = PurchaseHistoryLine
    rows = (await session.execute(
        select(Client.business_type, Client.moysklad_id, state, line)
        .outerjoin(state, state.client_id == Client.id)
        .outerjoin(line, and_(line.client_id == state.client_id,
                             state.counterparty_id == func.lower(Client.moysklad_id),
                             line.moment_msk >= start, line.moment_msk < end))
        .where(Client.id == client_id, Client.registration_status == "active")
    )).all()
    if not rows:
        raise PurchaseProfileAccessError("Профиль доступен только для активного клиента")
    business_type, counterparty_id, snapshot, _ = rows[0]
    period = None
    if not counterparty_id:
        status = "unlinked"
    elif snapshot is None:
        status = "missing"
    elif snapshot.counterparty_id is None:
        status = "legacy"
    elif snapshot.counterparty_id != counterparty_id.lower():
        status = "changed"
    else:
        status = "loaded"
        period = snapshot.window_start, snapshot.window_end_exclusive
    lines = [HistoryLine(row.item_id, row.assortment_type, row.document_id, row.source_kind, row.quantity, row.moment_msk)
             for _, _, _, row in rows if row is not None and period and period[0] <= row.moment_msk.date() < period[1]]
    catalog, stamps = await load_catalog(session) if catalog_snapshot is None else catalog_snapshot
    return build_profile(today=today, business_type=business_type, snapshot_status=status,
                         snapshot_period=period, lines=lines, catalog=catalog,
                         warehouse_snapshots=stamps, limit=limit)
