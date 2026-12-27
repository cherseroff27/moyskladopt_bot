"""Чтение заявок для веб-кабинета: фильтры, история, сводка открытого спроса.

Изменение статуса выполняется только существующим admin_transition.
"""
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.client import Client
from app.models.supply_request import SupplyRequest as R, SupplyRequestHistory as H
from app.services.supply_request_service import (
    OPEN, STATUSES, TRANSITIONS, WAREHOUSES, RequestError, validate_request_id,
)

MSK = timezone(timedelta(hours=3))
PAGE_SIZE = 30
GROUPS = {"all": tuple(STATUSES), "open": tuple(OPEN), "closed": ("fulfilled", "declined", "cancelled")}


def pagination(raw: str) -> int:
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal() or len(raw) > 5:
        raise RequestError("Некорректная страница")
    page = int(raw)
    if not 1 <= page <= 10000:
        raise RequestError("Некорректная страница")
    return page


def date_boundary(raw: str, *, end: bool = False) -> datetime | None:
    if not raw:
        return None
    try:
        day = date.fromisoformat(raw)
        if day.isoformat() != raw or day.year < 1900 or day.year > 9998:
            raise ValueError
        return datetime.combine(day + timedelta(days=int(end)), time.min, tzinfo=MSK).astimezone(timezone.utc)
    except (ValueError, OverflowError, TypeError) as exc:
        raise RequestError("Некорректная дата") from exc


def filters(*, status: str, warehouse: str, q: str, date_from: str, date_to: str) -> list:
    if status not in GROUPS and status not in STATUSES:
        raise RequestError("Неизвестный статус")
    if warehouse not in ("all", *WAREHOUSES):
        raise RequestError("Неизвестная торговая точка")
    q = q.strip()
    if len(q) > 200:
        raise RequestError("Запрос поиска слишком длинный")
    start, end = date_boundary(date_from), date_boundary(date_to, end=True)
    if start and end and start >= end:
        raise RequestError("Начало периода не может быть позже конца")
    clauses = [R.status.in_(GROUPS.get(status, (status,)))]
    if warehouse != "all":
        clauses.append(R.warehouse_code == warehouse)
    if start:
        clauses.append(R.created_at >= start)
    if end:
        clauses.append(R.created_at < end)
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        matches = [column.ilike(pattern, escape="\\") for column in
                   (R.product_name, Client.full_name, Client.organization_name, Client.phone)]
        if q.isascii() and q.isdecimal() and len(q) <= 19 and 0 < int(q) < 2**63:
            matches.append(R.id == int(q))
        clauses.append(or_(*matches))
    return clauses


def row_data(r, client) -> dict:
    # Не сериализуем ORM целиком: токен создания заявки не выходит в HTTP API.
    return {
        "id": str(r.id), "product_name": r.product_name, "catalog_item": bool(r.moysklad_id),
        "quantity": str(r.quantity), "unit": r.unit, "warehouse": r.warehouse_code,
        "warehouse_name": WAREHOUSES[r.warehouse_code], "status": r.status,
        "status_label": STATUSES[r.status], "created_at": r.created_at.isoformat(),
        "updated_at": r.updated_at.isoformat(), "client_name": client.full_name,
        "organization": client.organization_name, "phone": client.phone,
        "comment": r.comment, "staff_comment": r.staff_comment,
        "transitions": [{"value": key, "label": label} for key, label in STATUSES.items()
                        if key in TRANSITIONS[r.status]],
    }


async def list_requests(session: AsyncSession, *, page: int, clauses: list) -> dict:
    base = select(R, Client).join(Client, R.client_id == Client.id).where(*clauses)
    total = await session.scalar(select(func.count()).select_from(R).join(Client, R.client_id == Client.id)
                                 .where(*clauses))
    rows = (await session.execute(base.order_by(R.created_at.desc(), R.id.desc())
                                 .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).all()
    return {"items": [row_data(r, client) for r, client in rows],
            "total": total, "page": page, "page_size": PAGE_SIZE}


async def request_details(session: AsyncSession, request_id: str) -> dict | None:
    rid = validate_request_id(request_id)
    record = (await session.execute(select(R, Client).join(Client, R.client_id == Client.id)
                                    .where(R.id == rid))).one_or_none()
    if not record:
        return None
    data = row_data(*record)
    rows = (await session.scalars(select(H).where(H.request_id == rid)
                                  .order_by(H.created_at.asc(), H.id.asc()))).all()
    data["history"] = [
        {"actor": str(h.actor_telegram_id), "from": h.from_status, "to": h.to_status,
         "comment": h.comment, "created_at": h.created_at.isoformat()}
        for h in rows
    ]
    return data


async def demand_summary(session: AsyncSession, *, page: int) -> dict:
    # Товары с UUID объединяем только при совпадении склада и единицы.
    # Свободный текст не считаем идентичным товаром даже при одинаковом названии.
    custom_id = case((R.moysklad_id.is_(None), R.id), else_=None)
    grouped = (
        select(R.moysklad_id.label("item_id"), custom_id.label("custom_id"), R.warehouse_code.label("warehouse"),
               R.unit.label("unit"), func.max(R.product_name).label("name"),
               func.sum(R.quantity).label("quantity"), func.count(R.id).label("requests"),
               func.count(func.distinct(R.client_id)).label("clients"))
        .where(R.status.in_(OPEN))
        .group_by(R.moysklad_id, custom_id, R.warehouse_code, R.unit).subquery()
    )
    total = await session.scalar(select(func.count()).select_from(grouped))
    stmt = select(grouped).order_by(grouped.c.requests.desc(), grouped.c.name.asc(),
                                     grouped.c.warehouse.asc(), grouped.c.unit.asc(),
                                     grouped.c.item_id.asc(), grouped.c.custom_id.asc())
    rows = (await session.execute(stmt.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).mappings().all()
    return {"items": [
        {"product_name": r["name"], "catalog_item": bool(r["item_id"]),
         "quantity": str(r["quantity"]), "unit": r["unit"], "warehouse_name": WAREHOUSES[r["warehouse"]],
         "request_count": r["requests"], "client_count": r["clients"]} for r in rows
    ], "total": total, "page": page, "page_size": PAGE_SIZE}
