"""Чтение регистраций для кабинета; решения принимает registration_review_service."""
from sqlalchemy import func, or_, select

from app.core.business_types import BUSINESS_TYPES
from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.services.registration_review_service import VERIFICATION_METHODS

STATUSES = {
    "pending": "Анкета не завершена",
    "awaiting_verification": "Ожидает проверки",
    "active": "Подтверждена",
    "rejected": "Отклонена",
}
DECISIONS = {
    "approved": "Подтверждение",
    "rejected": "Отклонение",
    "approval_revoked": "Отмена подтверждения",
    "rejection_revoked": "Отмена отказа",
}
PAGE_SIZE = 30


def decimal_id(raw: str, *, maximum: int = 2**31 - 1, allow_zero: bool = False) -> int:
    if (not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal()
            or len(raw) > len(str(maximum))):
        raise ValueError("Некорректный идентификатор")
    value = int(raw)
    if not int(not allow_zero) <= value <= maximum:
        raise ValueError("Некорректный идентификатор")
    return value


def filters(status: str, query: str):
    if status != "all" and status not in STATUSES:
        raise ValueError("Неизвестный статус регистрации")
    query = query.strip()
    if len(query) > 200:
        raise ValueError("Запрос поиска слишком длинный")
    clauses = [] if status == "all" else [Client.registration_status == status]
    if query:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        matches = [column.ilike(pattern, escape="\\") for column in
                   (Client.full_name, Client.organization_name, Client.phone)]
        if query.isascii() and query.isdecimal() and len(query) <= 19:
            value = int(query)
            if 0 < value < 2**63:
                matches.append(Client.telegram_id == value)
                if value < 2**31:
                    matches.append(Client.id == value)
        clauses.append(or_(*matches))
    return clauses


def row_data(client) -> dict:
    return {
        "id": str(client.id), "telegram_id": str(client.telegram_id),
        "full_name": client.full_name, "organization_name": client.organization_name,
        "phone": client.phone, "business_type": BUSINESS_TYPES.get(client.business_type, client.business_type),
        "status": client.registration_status, "status_label": STATUSES.get(client.registration_status, client.registration_status),
        "moysklad_id": client.moysklad_id, "created_at": client.created_at.isoformat(),
    }


async def list_clients(session, *, status: str, query: str, page: int) -> dict:
    clauses = filters(status, query)
    total = await session.scalar(select(func.count()).select_from(Client).where(*clauses))
    rows = (await session.scalars(select(Client).where(*clauses)
                                  .order_by(Client.created_at.desc(), Client.id.desc())
                                  .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).all()
    return {"items": [row_data(client) for client in rows],
            "total": total, "page": page, "page_size": PAGE_SIZE}


async def client_details(session, client_id: int, admin_id: int) -> dict | None:
    client = await session.get(Client, client_id)
    if client is None:
        return None
    data = row_data(client)
    history = (await session.scalars(select(RegistrationDecision).where(RegistrationDecision.client_id == client_id)
                                     .order_by(RegistrationDecision.id.desc()).limit(100))).all()
    latest = history[0] if history else None
    data["revision"] = str(latest.id if latest else 0)
    data["methods"] = VERIFICATION_METHODS
    data["can_approve"] = client.registration_status == "awaiting_verification" and client.telegram_id != admin_id
    data["can_reject"] = client.registration_status == "awaiting_verification"
    data["can_revoke"] = bool(latest and (
        (client.registration_status == "active" and latest.decision == "approved" and latest.moysklad_id == client.moysklad_id)
        or (client.registration_status == "rejected" and latest.decision == "rejected")
    ))
    data["history"] = [{
        "id": str(d.id), "admin": str(d.admin_telegram_id),
        "decision": DECISIONS.get(d.decision, d.decision), "counterparty_id": d.moysklad_id,
        "method": VERIFICATION_METHODS.get(d.verification_method, d.verification_method),
        "comment": d.comment, "created_at": d.created_at.isoformat(),
    } for d in history]
    return data
