"""A3: isolated SQL and mocked HTTP/Telegram; no production data or network."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import UUID

import httpx
from aiohttp.test_utils import make_mocked_request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models.client import Client
from app.models.registration_decision import RegistrationDecision
from app.services import registration_admin_service as read
from app.services import registration_review_service as review
from app.web.classification_app import build_app
from app.web.classification_auth import Sessions

CP = str(UUID(int=1))
COMMENT = "Проверка полномочий сотрудником"


class ReadTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite:///:memory:")
        for table in (Client, RegistrationDecision):
            table.__table__.create(engine)
        self.session = Session(engine)
        self.addCleanup(engine.dispose)
        self.addCleanup(self.session.close)
        self.db = SimpleNamespace(
            execute=AsyncMock(side_effect=self.session.execute),
            scalar=AsyncMock(side_effect=self.session.scalar),
            scalars=AsyncMock(side_effect=self.session.scalars),
            get=AsyncMock(side_effect=self.session.get),
            flush=AsyncMock(side_effect=self.session.flush),
            add=Mock(side_effect=self.session.add),
        )
        self.session.add_all([
            Client(id=1, telegram_id=701, full_name="Anna", organization_name="Cafe One", phone="+7991", registration_status="awaiting_verification"),
            Client(id=2, telegram_id=702, full_name="Boris", organization_name="Cafe % Two", registration_status="active", moysklad_id=CP),
            Client(id=3, telegram_id=703, full_name="Chris", registration_status="rejected"),
            Client(id=4, telegram_id=704, registration_status="pending"),
        ])
        self.session.add_all([
            RegistrationDecision(id=1, client_id=2, admin_telegram_id=999, decision="approved", moysklad_id=CP, verification_method="company_call", comment=COMMENT),
            RegistrationDecision(id=2, client_id=3, admin_telegram_id=999, decision="rejected", comment=COMMENT),
        ])
        self.session.commit()

    async def test_list_filters_identifiers_and_literal_percent(self):
        for status, query, expected in [
            ("awaiting_verification","Cafe",["1"]),
            ("all","%",["2"]),
            ("all","702",["2"]),
            ("all","4",["4"]),
            ("all","+7991",["1"]),
        ]:
            with self.subTest(query=query, status=status):
                result = await read.list_clients(self.db, status=status, query=query, page=1)
                self.assertEqual([r["id"] for r in result["items"]], expected)
                self.assertEqual(result["total"], len(expected))
        self.assertEqual((await read.list_clients(self.db,status="all",query="",page=2))["items"], [])

    async def test_card_rights_and_history(self):
        own = await read.client_details(self.db,1,701)
        self.assertFalse(own["can_approve"])
        self.assertTrue(own["can_reject"])
        self.assertEqual(own["revision"],"0")
        other = await read.client_details(self.db,1,999)
        self.assertTrue(other["can_approve"])
        active = await read.client_details(self.db,2,999)
        self.assertTrue(active["can_revoke"])
        self.assertEqual(active["history"][0]["admin"],"999")
        self.assertEqual(active["revision"],"1")
        self.assertTrue((await read.client_details(self.db,3,999))["can_revoke"])
        self.assertFalse((await read.client_details(self.db,4,999))["can_approve"])
        self.assertIsNone(await read.client_details(self.db,99,999))

    def test_strict_filter_and_id_validation(self):
        for status, query in [("bad",""),("all","x"*201)]:
            with self.assertRaises(ValueError):
                read.filters(status, query)
        for value in ("0","-1","1.2","١","9"*20,1,True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                read.decimal_id(value)
        self.assertEqual(read.decimal_id("0", allow_zero=True), 0)

    async def test_approval_and_revoke_retains_history_and_rejects_stale_revision(self):
        with patch.object(review,"is_admin",return_value=True), patch.object(review,"get_counterparty",AsyncMock(return_value={"id":CP,"archived":False})):
            did = await review.approve_registration(self.db,1,999,CP,"company_call",COMMENT,expected_revision="0")
            approved = await read.client_details(self.db,1,999)
            self.assertEqual(approved["status"],"active")
            self.assertEqual(approved["moysklad_id"],CP)
            self.assertEqual(approved["revision"], str(did))
            revoked = await review.revoke_registration_approval(self.db,1,did,999,COMMENT)
            with self.assertRaises(review.RegistrationReviewConflict):
                await review.reject_registration(self.db,1,999,COMMENT,expected_revision="0")
            pending = await read.client_details(self.db,1,999)
            self.assertEqual(pending["status"],"awaiting_verification")
            self.assertIsNone(pending["moysklad_id"])
            self.assertEqual(pending["revision"],str(revoked))
            self.assertEqual(len(pending["history"]),2)
            rejected = await review.reject_registration(self.db,1,999,COMMENT,expected_revision=str(revoked))
            self.assertEqual((await read.client_details(self.db,1,999))["status"],"rejected")
            await review.revoke_registration_rejection(self.db,1,rejected,999,COMMENT)
            self.assertEqual((await read.client_details(self.db,1,999))["status"],"awaiting_verification")

    async def test_self_approval_and_archived_counterparty_do_not_change_client(self):
        with patch.object(review,"is_admin",return_value=True), patch.object(review,"get_counterparty",AsyncMock(return_value={"id":CP,"archived":False})) as get:
            with self.assertRaises(PermissionError):
                await review.approve_registration(self.db,1,701,CP,"company_call",COMMENT,expected_revision="0")
            get.return_value={"id":CP,"archived":True}
            with self.assertRaises(ValueError):
                await review.approve_registration(self.db,1,999,CP,"company_call",COMMENT,expected_revision="0")
        result = await read.client_details(self.db,1,999)
        self.assertEqual(result["status"],"awaiting_verification")
        self.assertFalse(result["history"])


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sessions = Sessions()
        self.addCleanup(patch.stopall)
        patch("app.web.classification_auth.require_classification_admin").start()
        self.role = patch("app.web.classification_app.is_admin",return_value=True).start()
        self.token = self.sessions.issue(999)
        self.db = MagicMock()
        manager = MagicMock()
        manager.__aenter__.return_value = self.db
        self.factory = patch("app.web.registrations_api.async_session_factory",return_value=manager).start()
        self.app = build_app(sessions=self.sessions)

    async def request(self, method, path, *, token=True, origin="http://admin.example.test", body=None, app=None):
        headers={"Host":"admin.example.test"}
        if token:
            headers["Cookie"]=f"ecz_classify={self.token}"
        if origin:
            headers["Origin"]=origin
        app=app or self.app
        request=make_mocked_request(method,path,headers=headers,app=app)
        if body is not None:
            request._read_bytes=json.dumps(body).encode()
        match=await app.router.resolve(request)
        request._match_info=match
        return await app.middlewares[0](request,match.handler)

    async def test_classifier_cannot_access_page_or_any_registration_api(self):
        self.role.return_value=False
        self.assertEqual((await self.request("GET","/registrations")).status,302)
        for method,path in [
            ("GET","/api/registrations"),("GET","/api/registrations/1"),
            ("POST","/api/registrations/counterparties/search"),
            ("GET","/api/registrations/counterparties/"+CP),
            ("POST","/api/registrations/1/decision"),
        ]:
            for token in (True,False):
                self.assertEqual((await self.request(method,path,token=token)).status,403)
        self.factory.assert_not_called()

    async def test_admin_page_and_list(self):
        response = await self.request("GET","/registrations")
        self.assertEqual(response.status,200)
        self.assertIn('"/admin_registration.js?v=',response.text)
        listing={"items":[],"total":0,"page":1,"page_size":30}
        with patch.object(read,"list_clients",AsyncMock(return_value=listing)) as query:
            response=await self.request("GET","/api/registrations?status=active&q=Cafe")
        self.assertEqual(json.loads(response.text),listing)
        self.assertEqual(query.call_args.kwargs["status"],"active")

    async def test_wrong_origin_and_invalid_decision_never_reach_db_or_external_api(self):
        body={"action":"reject","revision":"0","comment":COMMENT}
        with patch("app.web.registrations_api.search_counterparties",AsyncMock()) as search:
            self.assertEqual((await self.request("POST","/api/registrations/counterparties/search",origin="https://other.example",body={"query":"Cafe"})).status,403)
            search.assert_not_awaited()
        self.assertEqual((await self.request("POST","/api/registrations/1/decision",origin="https://other.example",body=body)).status,403)
        for invalid in [dict(body,comment="short"),dict(body,revision=True),dict(body,extra="not allowed")]:
            self.assertEqual((await self.request("POST","/api/registrations/1/decision",body=invalid)).status,400)
        self.factory.assert_not_called()

    async def test_counterparty_search_preview_whitelist_and_external_failure(self):
        with patch("app.web.registrations_api.search_counterparties",AsyncMock(return_value=[{"id":CP,"name":"Cafe","meta":"secret"}])) as search:
            response=await self.request("POST","/api/registrations/counterparties/search",body={"query":"Cafe"})
            self.assertEqual(json.loads(response.text),{"items":[{"id":CP,"name":"Cafe"}]})
            search.assert_awaited_once_with("Cafe",limit=20)
        with patch("app.web.registrations_api.get_counterparty",AsyncMock(return_value={"id":CP,"name":"Cafe","archived":False,"secret":"omit"})):
            result=json.loads((await self.request("GET","/api/registrations/counterparties/"+CP)).text)
            self.assertEqual(result["id"],CP)
            self.assertIs(result["archived"],False)
            self.assertNotIn("secret",result)
        with patch("app.web.registrations_api.search_counterparties",AsyncMock(side_effect=httpx.ConnectTimeout("sensitive"))):
            response=await self.request("POST","/api/registrations/counterparties/search",body={"query":"Cafe"})
            self.assertEqual(response.status,502)
            self.assertNotIn("sensitive",response.text)
        self.factory.assert_not_called()

    async def test_approval_commits_and_no_local_notification(self):
        with patch.object(review,"approve_registration",AsyncMock(return_value=12)) as approve:
            response=await self.request("POST","/api/registrations/1/decision",body={
                "action":"approve","revision":"0","comment":COMMENT,"counterparty_id":CP,"method":"company_call"})
        self.assertEqual(response.status,200)
        self.assertEqual(json.loads(response.text),{"decision_id":"12","status":"active","notification":"disabled"})
        approve.assert_awaited_once_with(self.db,1,999,CP,"company_call",COMMENT,expected_revision="0")
        self.db.begin.return_value.__aexit__.assert_awaited_once()

    async def test_stale_returns_409(self):
        with patch.object(review,"reject_registration",AsyncMock(side_effect=review.RegistrationReviewConflict("changed"))):
            response=await self.request("POST","/api/registrations/1/decision",body={"action":"reject","revision":"0","comment":COMMENT})
        self.assertEqual(response.status,409)
        self.assertTrue(json.loads(response.text)["conflict"])

    async def test_public_notification_failure_after_commit(self):
        async def send(*args):
            self.db.begin.return_value.__aexit__.assert_awaited_once()
            raise TimeoutError("test")
        bot_manager=MagicMock()
        bot_manager.__aenter__.return_value=object()
        with patch.object(review,"reject_registration",AsyncMock(return_value=12)), \
                patch("aiogram.Bot",return_value=bot_manager), \
                patch("app.services.registration_notification_service.notify_registration_result",AsyncMock(side_effect=send)) as notify:
            app=build_app(sessions=self.sessions,token="unit-test-only",public_origin="https://admin.example.test")
            response=await self.request("POST","/api/registrations/1/decision",app=app,origin="https://admin.example.test",
                                         body={"action":"reject","revision":"0","comment":COMMENT})
        self.assertEqual(response.status,200)
        self.assertEqual(json.loads(response.text)["notification"],"failed")
        notify.assert_awaited_once()
