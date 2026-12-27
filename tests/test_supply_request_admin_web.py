"""A2: реальные SQL-запросы на изолированной in-memory SQLite и HTTP-граница без сети."""
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp.test_utils import make_mocked_request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.client import Client
from app.models.stock import StockItem
from app.models.supply_request import SupplyRequest, SupplyRequestHistory
from app.services import supply_request_admin_service as read
from app.services import supply_request_service as service
from app.web.classification_app import build_app
from app.web.classification_auth import Sessions


class ReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        for table in (Client, StockItem, SupplyRequest, SupplyRequestHistory):
            table.__table__.create(self.engine)
        self.session = Session(self.engine)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.session.close)
        self.db = SimpleNamespace(execute=AsyncMock(side_effect=self.session.execute),
                                  scalar=AsyncMock(side_effect=self.session.scalar),
                                  scalars=AsyncMock(side_effect=self.session.scalars))
        self.session.add_all([
            Client(id=1, telegram_id=701, full_name="Anna", organization_name="Cafe One", phone="+7991"),
            Client(id=2, telegram_id=702, full_name="Boris", organization_name="Cafe Two", phone="+7992"),
            Client(id=3, telegram_id=703, full_name="Chris"),
            Client(id=4, telegram_id=704, full_name="Dana"),
            StockItem(moysklad_id="item-1", name="Cheese", stock=Decimal("0"), reserve=Decimal("0"), free_on_hand=Decimal("0")),
        ])
        t = datetime(2026, 12, 27, 8, tzinfo=timezone.utc)
        for rid, client, item, name, warehouse, unit, quantity, status in [
            (1, 1, "item-1", "Cheese", "main", "kg", "2.5", "new"),
            (2, 2, "item-1", "Cheese", "main", "kg", "3", "planned"),
            (3, 1, "item-1", "Cheese", "sample", "kg", "4", "ordered"),
            (4, 3, "item-1", "Cheese", "main", "box", "1", "reviewing"),
            (5, 1, None, "Custom% cheese", "main", "kg", "2", "new"),
            (6, 2, None, "Custom% cheese", "main", "kg", "3", "new"),
            (7, 4, "item-1", "Cheese", "main", "kg", "20", "fulfilled"),
        ]:
            self.session.add(SupplyRequest(id=rid, client_id=client, moysklad_id=item, product_name=name,
                                            warehouse_code=warehouse, quantity=Decimal(quantity), unit=unit,
                                            status=status, token=f"{rid:032x}", created_at=t, updated_at=t))
        self.session.add(SupplyRequestHistory(id=1, request_id=1, actor_telegram_id=701,
                                               from_status=None, to_status="new", comment="Создана", created_at=t))
        self.session.commit()

    def clauses(self, **kwargs):
        values = dict(status="all", warehouse="all", q="", date_from="", date_to="")
        values.update(kwargs)
        return read.filters(**values)

    async def test_list_filters_and_no_private_token(self):
        result = await read.list_requests(self.db, page=1, clauses=self.clauses(status="open", warehouse="main", q="Cafe One"))
        self.assertEqual({r["id"] for r in result["items"]}, {"1", "5"})
        self.assertEqual(result["total"], 2)
        self.assertNotIn("token", result["items"][0])
        result = await read.list_requests(self.db, page=1, clauses=self.clauses(q="%"))
        self.assertEqual({r["id"] for r in result["items"]}, {"5", "6"})
        result = await read.list_requests(self.db, page=1, clauses=self.clauses(q="2", status="planned"))
        self.assertEqual([r["id"] for r in result["items"]], ["2"])

    async def test_date_range_and_validation(self):
        result = await read.list_requests(self.db, page=1, clauses=self.clauses(date_from="2026-12-27", date_to="2026-12-27"))
        self.assertEqual(result["total"], 7)
        result = await read.list_requests(self.db, page=1, clauses=self.clauses(date_to="2026-12-26"))
        self.assertEqual(result["total"], 0)
        self.assertEqual(read.date_boundary("2026-12-27", end=True).astimezone(timezone.utc).isoformat(),
                         "2026-12-27T21:00:00+00:00")
        for kwargs in ({"date_from":"2026-12-28","date_to":"2026-12-27"}, {"status":"bad"}, {"warehouse":"bad"}, {"q":"x"*201}):
            with self.subTest(kwargs=kwargs), self.assertRaises(service.RequestError):
                self.clauses(**kwargs)

    async def test_demand_excludes_closed_and_separates_unit_warehouse_and_custom(self):
        data = await read.demand_summary(self.db, page=1)
        self.assertEqual(data["total"], 5)
        combined = [r for r in data["items"] if r["request_count"] == 2]
        self.assertEqual(len(combined), 1)
        self.assertEqual(Decimal(combined[0]["quantity"]), Decimal("5.5"))
        self.assertEqual(combined[0]["client_count"], 2)
        self.assertEqual(combined[0]["unit"], "kg")
        self.assertEqual(len([r for r in data["items"] if not r["catalog_item"]]), 2)

    async def test_detail_and_history(self):
        result = await read.request_details(self.db, "1")
        self.assertEqual(result["history"][0]["actor"], "701")
        self.assertEqual(result["history"][0]["to"], "new")
        self.assertEqual({t["value"] for t in result["transitions"]}, {"reviewing", "planned", "declined"})
        self.assertIsNone(await read.request_details(self.db, "999"))


class StatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_conflict_detected_under_lock_even_if_transition_would_be_legal(self):
        req = SimpleNamespace(id=1, client_id=1, status="reviewing")
        db = SimpleNamespace(scalar=AsyncMock(return_value=req), add=Mock())
        with self.assertRaises(service.RequestConflict):
            await service.admin_transition(db, admin_id=7001, request_id=1,
                                           new_status="planned", expected_status="new")
        self.assertEqual(req.status, "reviewing")
        db.add.assert_not_called()

    def test_notification_escapes_client_text(self):
        text = service.status_notification_text(1, "<product>", "declined", "<reason>")
        self.assertIn("&lt;product&gt;", text)
        self.assertIn("&lt;reason&gt;", text)
        self.assertNotIn("<product>", text)


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, app, method, path, *, token=None, origin=None, body=None):
        headers = {"Host": "admin.example.test"}
        if token:
            headers["Cookie"] = f"ecz_classify={token}"
        if origin:
            headers["Origin"] = origin
        request = make_mocked_request(method, path, headers=headers, app=app)
        if body is not None:
            request._read_bytes = json.dumps(body).encode()
        match = await app.router.resolve(request)
        request._match_info = match
        return await app.middlewares[0](request, match.handler)

    async def test_classifier_cannot_read_or_change_supply_requests(self):
        sessions = Sessions()
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=False), \
                patch("app.web.supply_requests_api.async_session_factory") as factory:
            app = build_app(sessions=sessions)
            token = sessions.issue(7002)
            for credential in (None, token):
                page = await self.request(app, "GET", "/supply-requests", token=credential)
                self.assertEqual(page.status, 302)
                for method, path in (("GET", "/api/supply-requests"), ("GET", "/api/supply-requests/demand"),
                                     ("GET", "/api/supply-requests/1"), ("POST", "/api/supply-requests/1/status")):
                    response = await self.request(app, method, path, token=credential)
                    self.assertEqual(response.status, 403)
            factory.assert_not_called()

    async def test_admin_write_origin_and_validation(self):
        sessions = Sessions()
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.supply_requests_api.async_session_factory") as factory:
            token = sessions.issue(7001)
            app = build_app(sessions=sessions)
            path = "/api/supply-requests/1/status"
            body = {"status":"planned", "expected_status":"new", "reason":None}
            response = await self.request(app, "POST", path, token=token, origin="https://other.example", body=body)
            self.assertEqual(response.status, 403)
            response = await self.request(app, "POST", path, token=token, origin="http://admin.example.test", body=dict(body, reason=[]))
            self.assertEqual(response.status, 400)
            factory.assert_not_called()

    async def test_admin_write_commits_and_local_notification_disabled(self):
        sessions = Sessions()
        db = MagicMock()
        manager = MagicMock()
        manager.__aenter__.return_value = db
        db.begin.return_value.__aenter__.return_value = None
        req = SimpleNamespace(id=1, product_name="test", status="planned", staff_comment=None)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.supply_requests_api.async_session_factory", return_value=manager), \
                patch("app.web.supply_requests_api.admin_transition", AsyncMock(return_value=(req, 701))) as transition:
            token = sessions.issue(7001)
            app = build_app(sessions=sessions)
            response = await self.request(app, "POST", "/api/supply-requests/1/status", token=token,
                                          origin="http://admin.example.test",
                                          body={"status":"planned", "expected_status":"new", "reason":None})
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text)["notification"], "disabled")
            self.assertEqual(transition.call_args.kwargs["admin_id"], 7001)
            self.assertEqual(transition.call_args.kwargs["expected_status"], "new")
            db.begin.return_value.__aexit__.assert_awaited_once()

    async def test_conflict_returns_409(self):
        sessions = Sessions()
        db = MagicMock()
        manager = MagicMock()
        manager.__aenter__.return_value = db
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.supply_requests_api.async_session_factory", return_value=manager), \
                patch("app.web.supply_requests_api.admin_transition", AsyncMock(side_effect=service.RequestConflict("changed"))):
            token = sessions.issue(7001)
            app = build_app(sessions=sessions)
            response = await self.request(app, "POST", "/api/supply-requests/1/status", token=token,
                                          origin="http://admin.example.test",
                                          body={"status":"planned", "expected_status":"new", "reason":None})
            self.assertEqual(response.status, 409)
            self.assertTrue(json.loads(response.text)["conflict"])

    async def test_admin_can_open_page_and_list(self):
        sessions = Sessions()
        manager = MagicMock()
        manager.__aenter__.return_value = object()
        listing = {"items": [], "total": 0, "page": 1, "page_size": 30}
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.supply_requests_api.async_session_factory", return_value=manager), \
                patch("app.web.supply_requests_api.read.list_requests", AsyncMock(return_value=listing)):
            app = build_app(sessions=sessions)
            token = sessions.issue(7001)
            page = await self.request(app, "GET", "/supply-requests", token=token)
            self.assertIn('"/admin_supply.js?v=', page.text)
            self.assertEqual(page.status, 200)
            result = await self.request(app, "GET", "/api/supply-requests?status=new", token=token)
            self.assertEqual(result.status, 200)
            self.assertEqual(json.loads(result.text), listing)

    async def test_public_notification_is_after_commit_and_failure_does_not_undo_status(self):
        sessions = Sessions()
        db = MagicMock()
        manager = MagicMock()
        manager.__aenter__.return_value = db
        req = SimpleNamespace(id=1, product_name="test", status="planned", staff_comment=None)
        async def send(*args, **kwargs):
            db.begin.return_value.__aexit__.assert_awaited_once()
            raise TimeoutError("test")
        bot_manager = MagicMock()
        bot = MagicMock()
        bot.send_message = AsyncMock(side_effect=send)
        bot_manager.__aenter__.return_value = bot
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.supply_requests_api.async_session_factory", return_value=manager), \
                patch("app.web.supply_requests_api.admin_transition", AsyncMock(return_value=(req, 701))), \
                patch("aiogram.Bot", return_value=bot_manager):
            token = sessions.issue(7001)
            app = build_app(sessions=sessions, token="unit-test-only", public_origin="https://admin.example.test")
            response = await self.request(app, "POST", "/api/supply-requests/1/status", token=token,
                                          origin="https://admin.example.test",
                                          body={"status":"planned", "expected_status":"new", "reason":None})
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text)["notification"], "failed")
            bot.send_message.assert_awaited_once()
