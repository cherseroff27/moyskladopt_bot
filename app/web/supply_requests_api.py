"""HTTP-граница A2. Роли и Origin проверяются до обращения к базе."""
import logging

from aiohttp import web

from app.db.database import async_session_factory
from app.services import supply_request_admin_service as read
from app.services.supply_request_service import (
    STATUSES, TRANSITIONS, RequestConflict, admin_transition, status_notification_text,
)


def install_supply_routes(app, *, require_admin, same_origin, notify=None, transitions_enabled=True):
    async def listing(request):
        require_admin(request)
        page = read.pagination(request.query.get("page", "1"))
        clauses = read.filters(
            status=request.query.get("status", "open"), warehouse=request.query.get("warehouse", "all"),
            q=request.query.get("q", ""), date_from=request.query.get("date_from", ""),
            date_to=request.query.get("date_to", ""),
        )
        async with async_session_factory() as session:
            return web.json_response(await read.list_requests(session, page=page, clauses=clauses))

    async def demand(request):
        require_admin(request)
        page = read.pagination(request.query.get("page", "1"))
        async with async_session_factory() as session:
            return web.json_response(await read.demand_summary(session, page=page))

    async def detail(request):
        require_admin(request)
        async with async_session_factory() as session:
            result = await read.request_details(session, request.match_info["request_id"])
        if result is None:
            return web.json_response({"error": "Заявка не найдена"}, status=404)
        if not transitions_enabled:
            result = dict(result, transitions=[])
        return web.json_response(result)

    async def transition(request):
        admin = require_admin(request)
        same_origin(request)
        if not transitions_enabled:
            return web.json_response({"error": "Обработка заявок откроется после запуска рабочих служб."}, status=503)
        body = await request.json()
        if (not isinstance(body, dict) or set(body) != {"status", "expected_status", "reason"}
                or not isinstance(body["status"], str) or body["status"] not in STATUSES
                or not isinstance(body["expected_status"], str) or body["expected_status"] not in TRANSITIONS
                or body["reason"] is not None and not isinstance(body["reason"], str)):
            raise ValueError("Некорректные данные изменения заявки")
        try:
            async with async_session_factory() as session, session.begin():
                req, owner = await admin_transition(
                    session, admin_id=admin, request_id=request.match_info["request_id"],
                    new_status=body["status"], reason=body["reason"], expected_status=body["expected_status"],
                )
                rid, product, status, reason = req.id, req.product_name, req.status, req.staff_comment
        except RequestConflict as exc:
            return web.json_response({"error": str(exc), "conflict": True}, status=409)
        # Только после commit. Сетевой сбой не откатывает сохранённый статус.
        notification = "disabled" if notify is None else "not_sent"
        if notify is not None and owner:
            try:
                await notify(owner, status_notification_text(rid, product, status, reason))
                notification = "sent"
            except Exception:
                logging.getLogger(__name__).warning("Заявка %s сохранена; уведомление клиенту не доставлено", rid)
                notification = "failed"
        return web.json_response({"id": str(rid), "status": status, "notification": notification})

    app.router.add_get("/api/supply-requests", listing)
    app.router.add_get("/api/supply-requests/demand", demand)
    app.router.add_get("/api/supply-requests/{request_id}", detail)
    app.router.add_post("/api/supply-requests/{request_id}/status", transition)
