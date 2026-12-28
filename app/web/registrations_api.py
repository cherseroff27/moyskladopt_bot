"""Админские маршруты регистрации. МойСклад в веб-кабинете только на чтение."""
import logging
from uuid import UUID

import httpx
from aiohttp import web

from app.db.database import async_session_factory
from app.integrations.moysklad.client import search_counterparties, get_counterparty
from app.services import registration_admin_service as read
from app.services import registration_review_service as review

logger = logging.getLogger(__name__)


def external_error():
    return web.json_response({"error": "Не удалось получить данные МойСклад. Повторите позже."}, status=502)


def install_registration_routes(app, *, require_admin, same_origin, notify=None,
                                external_reads_enabled=True, decisions_enabled=True):
    async def listing(request):
        require_admin(request)
        page = read.decimal_id(request.query.get("page", "1"), maximum=10000)
        async with async_session_factory() as session:
            return web.json_response(await read.list_clients(
                session, status=request.query.get("status", "awaiting_verification"),
                query=request.query.get("q", ""), page=page,
            ))

    async def detail(request):
        admin = require_admin(request)
        cid = read.decimal_id(request.match_info["client_id"])
        async with async_session_factory() as session:
            result = await read.client_details(session, cid, admin)
        if result is None:
            return web.json_response({"error": "Клиент не найден"}, status=404)
        # Match the UI's existing capability flags to the server's rollout gate.
        if not decisions_enabled:
            result = dict(result, can_approve=False, can_reject=False, can_revoke=False)
        elif not external_reads_enabled:
            result = dict(result, can_approve=False)
        return web.json_response(result)

    async def search(request):
        require_admin(request)
        same_origin(request)
        if not external_reads_enabled:
            return web.json_response({"error": "Подключение МойСклад ещё не включено."}, status=503)
        body = await request.json()
        if not isinstance(body, dict) or set(body) != {"query"} or not isinstance(body["query"], str):
            raise ValueError("Некорректный запрос поиска")
        q = body["query"].strip().strip('«»"\u201c\u201d').strip()
        if not 2 <= len(q) <= 200:
            raise ValueError("Введите от 2 до 200 символов")
        try:
            rows = await search_counterparties(q, limit=20)
            # Только названия и UUID; ссылки, токены и сырой ответ API не передаём.
            return web.json_response({"items": [{"id": str(UUID(row["id"])), "name": row["name"]} for row in rows]})
        except (httpx.HTTPError, ValueError, RuntimeError, KeyError, TypeError):
            return external_error()

    async def preview(request):
        require_admin(request)
        if not external_reads_enabled:
            return web.json_response({"error": "Подключение МойСклад ещё не включено."}, status=503)
        cid = str(UUID(request.match_info["counterparty_id"]))
        try:
            cp = await get_counterparty(cid)
            if cp.get("id") != cid:
                return external_error()
            return web.json_response({key: cp.get(key) for key in
                                      ("id", "name", "legal_title", "inn", "phone", "email", "archived")})
        except (httpx.HTTPError, ValueError, RuntimeError, KeyError, TypeError):
            return external_error()

    async def decide(request):
        admin = require_admin(request)
        same_origin(request)
        if not decisions_enabled:
            return web.json_response({"error": "Обработка регистраций откроется после запуска рабочих служб."}, status=503)
        cid = read.decimal_id(request.match_info["client_id"])
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("Некорректное решение")
        action = body.get("action")
        fields = {"action", "revision", "comment"}
        if action == "approve":
            fields |= {"counterparty_id", "method"}
        if action not in ("approve", "reject", "revoke_approval", "revoke_rejection") or set(body) != fields:
            raise ValueError("Некорректное решение")
        revision = str(read.decimal_id(body["revision"], allow_zero=True))
        comment = body["comment"]
        if not isinstance(comment, str) or not 10 <= len(comment.strip()) <= 1000:
            raise ValueError("Укажите основание от 10 до 1000 символов")
        if action == "approve":
            if not external_reads_enabled:
                return web.json_response({"error": "Подключение МойСклад ещё не включено."}, status=503)
            if not isinstance(body["counterparty_id"], str) or not isinstance(body["method"], str):
                raise ValueError("Выберите контрагента и способ проверки")
            cp = str(UUID(body["counterparty_id"]))
            if body["method"] not in review.VERIFICATION_METHODS:
                raise ValueError("Неизвестный способ проверки")
        try:
            async with async_session_factory() as session, session.begin():
                if action == "approve":
                    did = await review.approve_registration(session, cid, admin, cp, body["method"],
                                                            comment, expected_revision=revision)
                    status = "active"
                elif action == "reject":
                    did = await review.reject_registration(session, cid, admin, comment, expected_revision=revision)
                    status = "rejected"
                else:
                    if revision == "0":
                        raise ValueError("Нет решения для отмены")
                    revoke = review.revoke_registration_approval if action == "revoke_approval" else review.revoke_registration_rejection
                    did = await revoke(session, cid, int(revision), admin, comment)
                    status = "awaiting_verification"
        except review.RegistrationReviewConflict as error:
            return web.json_response({"error": str(error), "conflict": True}, status=409)
        except (httpx.HTTPError, RuntimeError):
            return external_error()

        notification = "disabled" if notify is None else "not_applicable"
        if notify is not None and status in ("active", "rejected"):
            try:
                notification = "sent" if await notify(cid, status) else "failed"
            except Exception:
                logger.warning("Решение %s сохранено; уведомление регистрации не доставлено", did)
                notification = "failed"
        return web.json_response({"decision_id": str(did), "status": status, "notification": notification})

    app.router.add_get("/api/registrations", listing)
    app.router.add_post("/api/registrations/counterparties/search", search)
    app.router.add_get("/api/registrations/counterparties/{counterparty_id}", preview)
    app.router.add_get("/api/registrations/{client_id}", detail)
    app.router.add_post("/api/registrations/{client_id}/decision", decide)
