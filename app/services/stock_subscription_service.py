"""Поиск и подписки на товар на конкретном складе.

Операции записи вызываются внутри session.begin(); сообщения Telegram здесь не отправляются.
"""
from decimal import Decimal
from uuid import UUID

from sqlalchemy import and_, case, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import WAREHOUSE_CODES, WarehouseStockItem, WarehouseStockSyncState

SEARCH_LIMIT = 8
LIST_LIMIT = 10


class SubscriptionAccessError(PermissionError):
    """Клиент отсутствует или ещё не активирован."""


def clean_search_term(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Поисковый запрос должен быть текстом")
    result = " ".join(value.split())
    if not 2 <= len(result) <= 80:
        raise ValueError("Введите от 2 до 80 символов для поиска")
    return result


def escape_like(value: str) -> str:
    return value.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def parse_stock_id(value: str) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Некорректный идентификатор товара") from exc


def validate_warehouse(value: str) -> str:
    if not isinstance(value, str) or value not in WAREHOUSE_CODES:
        raise ValueError("Неизвестный склад: используйте main или sample")
    return value


def display_quantity(value: Decimal) -> str:
    number = Decimal(value)
    return format(number.normalize(), "f").replace(".", ",")


async def require_active_client(session: AsyncSession, telegram_id: int) -> Client:
    if not isinstance(telegram_id, int) or isinstance(telegram_id, bool) or telegram_id <= 0:
        raise SubscriptionAccessError("Для подписок требуется подтверждённая регистрация")
    client = await session.scalar(select(Client).where(Client.telegram_id == telegram_id))
    if client is None or client.registration_status != "active":
        raise SubscriptionAccessError("Для подписок требуется подтверждённая регистрация")
    return client


async def find_items(
    session: AsyncSession, query: str, *, limit: int = SEARCH_LIMIT, offset: int = 0,
) -> list[StockItem]:
    """Поиск по названию/артикулу с релевантной сортировкой и постраничным просмотром.

    Все слова должны встречаться в названии или артикуле (в любом порядке).
    Экранируем %, _ и !, чтобы ввод клиента не становился SQL-шаблоном.
    Старые вызовы find_items(session, text) остаются совместимыми.
    """
    term = clean_search_term(query)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 10:
        raise ValueError("Неверный лимит поиска")
    if not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= 2000:
        raise ValueError("Неверная страница поиска")

    tokens = [escape_like(word) for word in term.split()]
    conditions = [
        or_(
            StockItem.name.ilike(f"%{token}%", escape="!"),
            StockItem.article.ilike(f"%{token}%", escape="!"),
        )
        for token in tokens
    ]
    full = escape_like(term)
    priority = case(
        (StockItem.name.ilike(full, escape="!"), 0),
        (StockItem.article.ilike(full, escape="!"), 1),
        (StockItem.name.ilike(f"{full}%", escape="!"), 2),
        (StockItem.article.ilike(f"{full}%", escape="!"), 3),
        else_=4,
    )
    stmt = (
        select(StockItem)
        .where(and_(*conditions))
        .order_by(priority.asc(), StockItem.name.asc(), StockItem.moysklad_id.asc())
        .offset(offset)
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def warehouse_snapshot_ready(session: AsyncSession) -> bool:
    states = (await session.scalars(select(WarehouseStockSyncState))).all()
    return {row.warehouse_code for row in states if row.completed_runs >= 1} == set(WAREHOUSE_CODES)


async def get_warehouse_quantities(session: AsyncSession, product_ids: list[str]) -> dict[tuple[str, str], Decimal]:
    if not product_ids:
        return {}
    stmt = select(WarehouseStockItem).where(WarehouseStockItem.moysklad_id.in_(product_ids))
    rows = (await session.scalars(stmt)).all()
    return {(row.moysklad_id, row.warehouse_code): Decimal(row.free_on_hand) for row in rows}


async def add_subscription(
    session: AsyncSession, telegram_id: int, stock_id: str, *, warehouse_code: str = "main",
) -> bool:
    client = await require_active_client(session, telegram_id)
    code = validate_warehouse(warehouse_code)
    item_id = parse_stock_id(stock_id)
    item_exists = await session.scalar(select(StockItem.moysklad_id).where(StockItem.moysklad_id == item_id))
    if item_exists is None:
        raise ValueError("Товар не найден в каталоге. Обновите поиск")
    stmt = (
        insert(StockSubscription)
        .values(client_id=client.id, moysklad_id=item_id, warehouse_code=code)
        .on_conflict_do_nothing(constraint="uq_stock_subscriptions_client_item")
        .returning(StockSubscription.id)
    )
    created_id = await session.scalar(stmt)
    return created_id is not None


async def remove_subscription(
    session: AsyncSession, telegram_id: int, stock_id: str, *, warehouse_code: str = "main",
) -> bool:
    client = await require_active_client(session, telegram_id)
    code = validate_warehouse(warehouse_code)
    item_id = parse_stock_id(stock_id)
    stmt = (
        delete(StockSubscription)
        .where(
            StockSubscription.client_id == client.id,
            StockSubscription.moysklad_id == item_id,
            StockSubscription.warehouse_code == code,
        )
        .returning(StockSubscription.id)
    )
    deleted_id = await session.scalar(stmt)
    return deleted_id is not None


async def list_subscriptions(
    session: AsyncSession, telegram_id: int, *, page: int = 1,
) -> list[tuple[StockSubscription, StockItem]]:
    client = await require_active_client(session, telegram_id)
    if not isinstance(page, int) or isinstance(page, bool) or not 1 <= page <= 200:
        raise ValueError("Номер страницы должен быть от 1 до 200")
    stmt = (
        select(StockSubscription, StockItem)
        .join(StockItem, StockItem.moysklad_id == StockSubscription.moysklad_id)
        .where(StockSubscription.client_id == client.id)
        .order_by(StockSubscription.created_at.asc(), StockSubscription.id.asc())
        .offset((page - 1) * LIST_LIMIT)
        .limit(LIST_LIMIT + 1)
    )
    return list((await session.execute(stmt)).all())
