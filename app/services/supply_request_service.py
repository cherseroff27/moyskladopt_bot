"""Бизнес-логика заявок на поставку. Ни Telegram, ни запросов записи в МойСклад."""
from __future__ import annotations

import csv
import io
import html
import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.trading_points import WAREHOUSE_NAMES as WAREHOUSES
from app.models.client import Client
from app.models.stock import StockItem
from app.models.supply_request import SupplyRequest, SupplyRequestHistory
from app.services.stock_subscription_service import require_active_client, validate_warehouse

STATUSES = {
    "new": "🆕 Новая", "reviewing": "👀 На рассмотрении",
    "planned": "📋 В плане закупки", "ordered": "🚚 Заказано поставщику",
    "fulfilled": "✅ Поставка подтверждена", "declined": "❌ Не сможем заказать",
    "cancelled": "🚫 Отменена клиентом",
}
OPEN = frozenset({"new", "reviewing", "planned", "ordered"})
CANCELLABLE = frozenset({"new", "reviewing", "planned"})
TRANSITIONS = {
    "new": frozenset({"reviewing", "planned", "declined"}),
    "reviewing": frozenset({"planned", "declined"}),
    "planned": frozenset({"ordered", "declined"}),
    "ordered": frozenset({"fulfilled", "declined"}),
    "fulfilled": frozenset(), "declined": frozenset(), "cancelled": frozenset(),
}
_QUANTITY_RE = re.compile(r"^([0-9]{1,7}(?:[.,][0-9]{1,3})?)\s+([a-zA-Zа-яА-ЯёЁ][a-zA-Zа-яА-ЯёЁ0-9.\- /]{0,30})$", re.UNICODE)


class RequestError(ValueError):
    pass


class RequestConflict(RequestError):
    """Карточка устарела из-за изменения в другом интерфейсе."""


def clean_name(text: str) -> str:
    value = " ".join((text or "").split())
    if not 3 <= len(value) <= 200 or any(ord(c) < 32 for c in value):
        raise RequestError("Введите название товара от 3 до 200 символов")
    return value


def clean_note(text: str | None, *, required: bool = False) -> str | None:
    value = " ".join((text or "").split())
    if len(value) > 500 or any(ord(c) < 32 for c in value):
        raise RequestError("Комментарий не должен превышать 500 символов")
    if required and len(value) < 10:
        raise RequestError("Укажите причину не менее 10 символов, чтобы клиент понял решение")
    return value or None


def parse_quantity(value: str) -> tuple[Decimal, str]:
    match = _QUANTITY_RE.fullmatch(" ".join((value or "").strip().split()))
    if not match:
        raise RequestError("Введите число и единицу, например: 3 коробки, 12 шт или 2,5 кг")
    try:
        number = Decimal(match.group(1).replace(",", "."))
    except InvalidOperation as exc:
        raise RequestError("Неверное количество") from exc
    if number <= 0 or number > 1000000:
        raise RequestError("Количество должно быть больше 0 и не больше 1 000 000")
    unit = match.group(2).strip()
    if len(unit) > 32:
        raise RequestError("Слишком длинная единица измерения")
    return number, unit


def validate_request_id(value: str | int) -> int:
    if not str(value).isascii() or not str(value).isdecimal() or not 1 <= int(value) <= 9223372036854775807:
        raise RequestError("Некорректный номер заявки")
    return int(value)


def validate_token(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise RequestError("Время заполнения истекло. Начните заявку заново")
    return value


async def create_request(session: AsyncSession, *, telegram_id: int, product_name: str,
                         warehouse_code: str, quantity: Decimal, unit: str, comment: str | None,
                         token: str, moysklad_id: str | None = None) -> tuple[int, bool]:
    """Возвращает (id, created). Уникальный токен и индекс защищают от повторных нажатий."""
    client = await require_active_client(session, telegram_id)
    code = validate_warehouse(warehouse_code)
    name = clean_name(product_name) if moysklad_id is None else ""
    note = clean_note(comment)
    token = validate_token(token)
    if not isinstance(quantity, Decimal) or not quantity.is_finite() or quantity <= 0 or quantity > 1000000 or quantity.as_tuple().exponent < -3:
        raise RequestError("Некорректное количество")
    if not isinstance(unit, str) or not 1 <= len(unit.strip()) <= 32 or any(ord(c) < 32 for c in unit):
        raise RequestError("Некорректная единица измерения")
    item_id = None
    if moysklad_id is not None:
        try:
            item_id = str(UUID(moysklad_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise RequestError("Неизвестная карточка товара") from exc
        item = await session.scalar(select(StockItem).where(StockItem.moysklad_id == item_id))
        if item is None:
            raise RequestError("Товар не найден в актуальном каталоге")
        name = item.name
    existing_token = await session.scalar(select(SupplyRequest.id).where(SupplyRequest.token == token))
    if existing_token is not None:
        return existing_token, False
    if item_id:
        existing_open = await session.scalar(select(SupplyRequest.id).where(
            SupplyRequest.client_id == client.id,
            SupplyRequest.moysklad_id == item_id,
            SupplyRequest.warehouse_code == code,
            SupplyRequest.status.in_(OPEN),
        ).order_by(SupplyRequest.id.desc()).limit(1))
        if existing_open is not None:
            return existing_open, False
    count_open = await session.scalar(select(func.count()).select_from(SupplyRequest).where(
        SupplyRequest.client_id == client.id, SupplyRequest.status.in_(OPEN)))
    if count_open >= 30:
        raise RequestError("Можно иметь не более 30 открытых заявок. Обратитесь к сотруднику ЕЦЗ")
    # При конкурентных повторах или открытых дублях RETURNING вернёт None.
    stmt = insert(SupplyRequest).values(
        client_id=client.id, moysklad_id=item_id, product_name=name,
        warehouse_code=code, quantity=quantity, unit=unit.strip(),
        comment=note, status="new", token=token,
    ).on_conflict_do_nothing().returning(SupplyRequest.id)
    request_id = await session.scalar(stmt)
    if request_id is None:
        existing = await session.scalar(select(SupplyRequest.id).where(SupplyRequest.token == token))
        if existing is None and item_id:
            existing = await session.scalar(select(SupplyRequest.id).where(
                SupplyRequest.client_id == client.id, SupplyRequest.moysklad_id == item_id,
                SupplyRequest.warehouse_code == code, SupplyRequest.status.in_(OPEN),
            ).order_by(SupplyRequest.id.desc()).limit(1))
        if existing is None:
            raise RequestError("Заявка уже обрабатывается. Проверьте раздел «Мои заявки»")
        return existing, False
    session.add(SupplyRequestHistory(
        request_id=request_id, actor_telegram_id=telegram_id, from_status=None, to_status="new",
        comment="Заявка клиента",
    ))
    return request_id, True


async def own_request(session: AsyncSession, *, telegram_id: int, request_id: int, lock: bool = False) -> SupplyRequest | None:
    client = await require_active_client(session, telegram_id)
    stmt = select(SupplyRequest).where(SupplyRequest.id == validate_request_id(request_id), SupplyRequest.client_id == client.id)
    if lock:
        stmt = stmt.with_for_update()
    return await session.scalar(stmt)


async def list_own(session: AsyncSession, telegram_id: int, *, page: int = 1, limit: int = 6) -> list[SupplyRequest]:
    client = await require_active_client(session, telegram_id)
    if not 1 <= page <= 100:
        raise RequestError("Неправильный номер страницы")
    stmt = select(SupplyRequest).where(SupplyRequest.client_id == client.id).order_by(
        SupplyRequest.created_at.desc(), SupplyRequest.id.desc(),
    ).offset((page - 1) * limit).limit(limit + 1)
    return list((await session.scalars(stmt)).all())


async def cancel_own(session: AsyncSession, *, telegram_id: int, request_id: int) -> tuple[SupplyRequest | None, bool]:
    request = await own_request(session, telegram_id=telegram_id, request_id=request_id, lock=True)
    if request is None:
        return None, False
    if request.status not in CANCELLABLE:
        return request, False
    before = request.status
    request.status = "cancelled"
    session.add(SupplyRequestHistory(request_id=request.id, actor_telegram_id=telegram_id,
                                     from_status=before, to_status="cancelled", comment="Отменено клиентом"))
    return request, True


async def list_for_admin(session: AsyncSession, *, status_group: str = "new", page: int = 1,
                         limit: int = 8) -> list[tuple[SupplyRequest, Client]]:
    if status_group not in ("new", "active", "closed") or not 1 <= page <= 100:
        raise RequestError("Некорректный раздел заявок")
    statuses = {"new": {"new"}, "active": {"reviewing", "planned", "ordered"},
                "closed": {"fulfilled", "declined", "cancelled"}}[status_group]
    stmt = (select(SupplyRequest, Client).join(Client, Client.id == SupplyRequest.client_id)
            .where(SupplyRequest.status.in_(statuses))
            .order_by(SupplyRequest.created_at.asc() if status_group != "closed" else SupplyRequest.created_at.desc(),
                      SupplyRequest.id.asc())
            .offset((page - 1) * limit).limit(limit + 1))
    return list((await session.execute(stmt)).all())


async def admin_transition(session: AsyncSession, *, admin_id: int, request_id: int,
                           new_status: str, reason: str | None = None,
                           expected_status: str | None = None) -> tuple[SupplyRequest, int]:
    if not isinstance(admin_id, int) or admin_id <= 0:
        raise RequestError("Некорректный сотрудник")
    rid = validate_request_id(request_id)
    request = await session.scalar(select(SupplyRequest).where(SupplyRequest.id == rid).with_for_update())
    if request is None:
        raise RequestError("Заявка не найдена")
    if expected_status is not None and request.status != expected_status:
        raise RequestConflict("Статус заявки уже изменился. Откройте карточку заново")
    if new_status not in TRANSITIONS.get(request.status, ()):
        raise RequestError("Статус заявки уже изменён или переход недопустим. Обновите карточку")
    note = clean_note(reason, required=(new_status == "declined"))
    previous = request.status
    request.status = new_status
    request.staff_comment = note
    request.last_admin_id = admin_id
    session.add(SupplyRequestHistory(request_id=request.id, actor_telegram_id=admin_id,
                                     from_status=previous, to_status=new_status, comment=note))
    owner_telegram_id = await session.scalar(select(Client.telegram_id).where(Client.id == request.client_id))
    return request, owner_telegram_id


def status_notification_text(request_id: int, product: str, new_status: str, reason: str | None) -> str:
    """Один и тот же текст для изменения заявки из Telegram и веб-кабинета."""
    text = (f"🛒 <b>Обновление заявки №{request_id}</b>\n\n"
            f"Товар: {html.escape(product, quote=False)}\nНовый статус: <b>{html.escape(STATUSES[new_status], quote=False)}</b>\n")
    if reason:
        text += f"Комментарий: {html.escape(reason, quote=False)}\n"
    return text + "\nЗаявка не резервирует товар. Сведения о готовности уточняйте у сотрудника ЕЦЗ."


def export_cell(text_value: object) -> str:
    """Защита от CSV/Excel formula injection и подмены строк."""
    value = str(text_value or "").replace("\r", " ").replace("\n", " ").replace("\t", " ").strip()
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def export_csv(rows: list[tuple[SupplyRequest, Client]]) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(("№ заявки", "Статус", "Товар", "UUID товара МойСклад", "Кол-во", "Ед.", "Склад",
                     "Клиент", "Организация", "Телефон", "Комментарий", "Создано UTC"))
    for rq, client in rows:
        writer.writerow([export_cell(x) for x in (
            rq.id, STATUSES[rq.status], rq.product_name, rq.moysklad_id or "", rq.quantity, rq.unit,
            WAREHOUSES[rq.warehouse_code], client.full_name, client.organization_name,
            client.phone, rq.comment, rq.created_at,
        )])
    return ("\ufeff" + stream.getvalue()).encode("utf-8")
