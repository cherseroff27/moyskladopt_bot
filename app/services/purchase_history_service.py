"""C1.1: строгий разбор отгрузок/возвратов и аналитика без уведомлений.

Не приписываем продажи Telegram-пользователю по телефону или имени:
связь строится исключительно через clients.moysklad_id после одобрения.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.moysklad.purchase_history import RawDocument, reference_identity, strict_uuid
from app.models.client import Client
from app.models.purchase_history import PurchaseHistoryLine, PurchaseHistorySyncState
from app.models.stock import StockItem
from app.models.stock_unit import StockUnit

MSK = timezone(timedelta(hours=3))
ALLOWED_ASSORTMENTS = ("product", "variant", "bundle")


@dataclass(frozen=True)
class ImportedLine:
    source_kind: str
    document_id: str
    position_id: str
    item_id: str
    assortment_type: str
    quantity: Decimal
    moment_msk: datetime


@dataclass(frozen=True)
class PreparedHistory:
    lines: tuple[ImportedLine, ...]
    demand_count: int
    salesreturn_count: int
    skipped_service: int


def period_bounds(days: int, *, today: date | None = None) -> tuple[datetime, datetime]:
    if not 7 <= days <= 365:
        raise ValueError("Интервал должен составлять 7–365 дней")
    today = today or datetime.now(MSK).date()
    start_date = today - timedelta(days=days - 1)
    return datetime.combine(start_date, datetime.min.time()), datetime.combine(today + timedelta(days=1), datetime.min.time())


def parse_moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Отсутствует дата документа")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Неизвестный формат даты документа") from exc
    if moment.tzinfo is not None:
        raise ValueError("Неожиданная часовая зона moment (ожидалось локальное время МСК)")
    return moment


def parse_positive_quantity(raw: object) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError("Количество в позиции отсутствует или некорректно")
    try:
        quantity = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Некорректное количество позиции") from exc
    if not quantity.is_finite() or quantity <= 0 or quantity > Decimal("999999999999"):
        raise ValueError("Количество позиции вне допустимого диапазона")
    if -quantity.as_tuple().exponent > 6:
        raise ValueError("Количество имеет больше шести знаков после запятой")
    return quantity


def prepare_history(
    documents: list[RawDocument], counterparty_id: str,
    start: datetime, end: datetime,
) -> PreparedHistory:
    agent_id = strict_uuid(counterparty_id)
    lines: list[ImportedLine] = []
    doc_ids: set[tuple[str, str]] = set()
    position_ids: set[tuple[str, str, str]] = set()
    counts = {"demand": 0, "salesreturn": 0}
    skipped_service = 0
    for item in documents:
        if item.kind not in counts:
            raise ValueError("Недопустимый тип документа")
        doc = item.payload
        if doc.get("applicable") is not True or doc.get("deleted") is True:
            raise ValueError("В выборку попал непроведённый или удалённый документ")
        _, doc_agent = reference_identity(doc.get("agent"), expected_types=("counterparty",))
        if doc_agent != agent_id:
            raise ValueError("Контрагент документа не совпадает с проверенным клиентом")
        document_id = strict_uuid(doc.get("id"))
        key = (item.kind, document_id)
        if key in doc_ids:
            raise ValueError("Дубликат документа в ответе API")
        doc_ids.add(key)
        moment = parse_moment(doc.get("moment"))
        if not start <= moment < end:
            raise ValueError("Документ вне запрошенного временного окна")
        counts[item.kind] += 1
        for pos in item.positions:
            pos_id = strict_uuid(pos.get("id"))
            pos_key = (item.kind, document_id, pos_id)
            if pos_key in position_ids:
                raise ValueError("Дублирующаяся позиция документа")
            position_ids.add(pos_key)
            assortment_type, item_id = reference_identity(
                pos.get("assortment"), expected_types=ALLOWED_ASSORTMENTS + ("service",)
            )
            qty = parse_positive_quantity(pos.get("quantity"))
            if assortment_type == "service":
                skipped_service += 1
                continue
            if item.kind == "salesreturn":
                qty = -qty
            lines.append(ImportedLine(
                source_kind=item.kind,
                document_id=document_id,
                position_id=pos_id,
                item_id=item_id,
                assortment_type=assortment_type,
                quantity=qty,
                moment_msk=moment,
            ))
    return PreparedHistory(tuple(lines), counts["demand"], counts["salesreturn"], skipped_service)


async def require_verified_client(
    session: AsyncSession, client_id: int, *, for_update: bool = False,
) -> Client:
    if client_id <= 0:
        raise ValueError("Некорректный ID клиента")
    client = await session.get(Client, client_id, with_for_update=for_update, populate_existing=for_update)
    if client is None or client.registration_status != "active" or not client.moysklad_id:
        raise RuntimeError("Требуется активный клиент, привязанный к контрагенту МойСклад")
    strict_uuid(client.moysklad_id)
    return client


async def save_history_snapshot(
    session: AsyncSession, *, client_id: int, counterparty_id: str,
    prepared: PreparedHistory, start: datetime, end: datetime,
    allow_empty_replace: bool = False,
) -> None:
    """В одной транзакции заменяем только историю одного проверенного клиента.

    Вызывающая сторона ОБЯЗАНА использовать session.begin().
    Сначала API целиком прочитан и проверен, потом единственная транзакция.
    """
    client = await require_verified_client(session, client_id, for_update=True)
    counterparty_id = strict_uuid(counterparty_id)
    if strict_uuid(client.moysklad_id) != counterparty_id:
        raise RuntimeError("Привязка контрагента изменилась во время загрузки")
    existing = await session.scalar(
        select(func.count()).select_from(PurchaseHistoryLine)
        .where(PurchaseHistoryLine.client_id == client_id)
    )
    if existing and not prepared.lines and not allow_empty_replace:
        raise RuntimeError(
            "Новый снимок пуст при ранее непустой истории. "
            "Сохранение отменено: проверьте права API и фильтр документов."
        )
    await session.execute(delete(PurchaseHistoryLine).where(PurchaseHistoryLine.client_id == client_id))
    session.add_all([
        PurchaseHistoryLine(
            client_id=client_id,
            source_kind=line.source_kind,
            document_id=line.document_id,
            position_id=line.position_id,
            item_id=line.item_id,
            assortment_type=line.assortment_type,
            quantity=line.quantity,
            moment_msk=line.moment_msk,
        ) for line in prepared.lines
    ])
    state = await session.get(PurchaseHistorySyncState, client_id)
    if state is None:
        state = PurchaseHistorySyncState(client_id=client_id)
        session.add(state)
    state.counterparty_id = counterparty_id
    state.window_start = start.date()
    state.window_end_exclusive = end.date()
    state.synced_at = datetime.now(timezone.utc)
    state.demand_count = prepared.demand_count
    state.salesreturn_count = prepared.salesreturn_count
    state.stored_lines = len(prepared.lines)
    state.skipped_service_lines = prepared.skipped_service
    await session.flush()


@dataclass(frozen=True)
class PurchaseRow:
    item_id: str
    name: str | None
    unit: str | None
    assortment_type: str
    purchased_quantity: Decimal
    returned_quantity: Decimal
    net_quantity: Decimal
    purchases_count: int
    last_purchase: date | None


async def summarize_client(session: AsyncSession, client_id: int, *, limit: int = 20) -> list[PurchaseRow]:
    """Выводим top по количеству отгрузочных документов, не смешивая ед. измерения.

    Для дальнейшего ML важно учитывать частоту заказов, а не сравнивать
    килограммы и штуки друг с другом как одну метрику.
    """
    client = await require_verified_client(session, client_id, for_update=True)
    state = await session.get(PurchaseHistorySyncState, client_id)
    if state is None:
        return []
    if state.counterparty_id != strict_uuid(client.moysklad_id):
        raise RuntimeError("Для текущей привязки нет подтверждённого снимка. Повторите импорт с --apply")
    rows = (await session.execute(
        select(PurchaseHistoryLine, StockItem.name, StockUnit.unit_name)
        .outerjoin(StockItem, StockItem.moysklad_id == PurchaseHistoryLine.item_id)
        .outerjoin(StockUnit, StockUnit.moysklad_id == PurchaseHistoryLine.item_id)
        .where(PurchaseHistoryLine.client_id == client_id)
    )).all()
    groups: dict[tuple[str, str], dict] = defaultdict(lambda: {
        "name": None, "unit": None, "purchased": Decimal(0), "returned": Decimal(0),
        "docids": set(), "last_purchase": None,
    })
    for line, name, unit in rows:
        key = (line.item_id, line.assortment_type)
        data = groups[key]
        data["name"] = name or data["name"]
        data["unit"] = unit or data["unit"]
        if line.source_kind == "demand":
            data["purchased"] += line.quantity
            data["docids"].add(line.document_id)
            d = line.moment_msk.date()
            if data["last_purchase"] is None or d > data["last_purchase"]:
                data["last_purchase"] = d
        else:
            data["returned"] += -line.quantity
    results = [PurchaseRow(
        item_id=key[0], assortment_type=key[1], name=g["name"], unit=g["unit"],
        purchased_quantity=g["purchased"], returned_quantity=g["returned"],
        net_quantity=g["purchased"] - g["returned"],
        purchases_count=len(g["docids"]), last_purchase=g["last_purchase"],
    ) for key, g in groups.items()]
    return sorted(results, key=lambda r: (-r.purchases_count, -(r.last_purchase.toordinal() if r.last_purchase else 0), r.item_id))[:limit]
