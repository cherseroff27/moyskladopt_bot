"""A4: общий интерфейс, роли, точные счётчики рабочего каталога."""
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import make_mocked_request
from sqlalchemy import create_engine, text

from app.services import product_classification_service as service
from app.web.classification_app import ASSETS, build_app
from app.web.classification_auth import Sessions


class SummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_query_excludes_archived_nonworking_absent_and_counts_once(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE classification_products (item_id TEXT PRIMARY KEY, in_catalog BOOLEAN, is_working BOOLEAN, archived BOOLEAN)"))
            conn.execute(text("CREATE TABLE product_classification_states (item_id TEXT PRIMARY KEY, status TEXT)"))
            conn.execute(text("INSERT INTO classification_products VALUES ('a',1,1,0),('b',1,1,0),('c',1,1,0),('d',1,1,0),('e',1,1,0),('f',0,1,0),('g',1,0,0),('h',1,1,1),('i',1,1,0)"))
            conn.execute(text("INSERT INTO product_classification_states VALUES ('a','new'),('b','classified'),('c','classified'),('d','none'),('e','deferred'),('f','classified'),('g','new'),('h','classified')"))
            db = SimpleNamespace(execute=AsyncMock(side_effect=conn.execute))
            with patch.object(service,"require_classification_admin"):
                result = await service.classification_summary(db, 701)
            self.assertEqual(result, {"total":5,"counts":{"new":1,"classified":2,"none":1,"deferred":1}})

    async def test_empty_summary_and_permission_before_query(self):
        result = MagicMock()
        result.all.return_value = []
        db = SimpleNamespace(execute=AsyncMock(return_value=result))
        with patch.object(service,"require_classification_admin"):
            self.assertEqual(await service.classification_summary(db, 701),
                             {"total":0,"counts":{"new":0,"classified":0,"none":0,"deferred":0}})
        db.execute.reset_mock()
        with patch.object(service,"require_classification_admin",side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                await service.classification_summary(db, 701)
        db.execute.assert_not_awaited()


class CabinetTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, app, path, token=None):
        headers={"Host":"admin.example.test"}
        if token:
            headers["Cookie"]=f"ecz_classify={token}"
        req=make_mocked_request("GET",path,headers=headers,app=app)
        match=await app.router.resolve(req)
        req._match_info=match
        return await app.middlewares[0](req,match.handler)

    async def test_classification_shell_assets_and_roles(self):
        sessions=Sessions()
        app=build_app(sessions=sessions)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin",side_effect=lambda actor: actor==701):
            for actor in (701,702):
                token=sessions.issue(actor)
                page=await self.request(app,"/classification",token)
                self.assertEqual(page.status,200)
                self.assertEqual(page.text.count("<html"),1)
                self.assertEqual(page.text.count('id="identity"'),1)
                self.assertIn('id="classification-section"',page.text)
                self.assertIn('id="logout"',page.text)
                self.assertIn('id="admin-reset" class="admin-reset" hidden',page.text)
                for asset in ("admin.css","admin.js","classification.css","classification.js"):
                    fingerprint=hashlib.sha256((ASSETS/asset).read_bytes()).hexdigest()[:16]
                    self.assertIn(f'"/{asset}?v={fingerprint}"',page.text)
                self.assertIn("frame-ancestors 'none'",page.headers["Content-Security-Policy"])
            self.assertNotIn('id="classification-section"',(await self.request(app,"/")).text)
            self.assertNotIn('"/classification.js?',(await self.request(app,"/")).text)
            self.assertEqual((await self.request(app,"/classification")).status,302)
            self.assertEqual((await self.request(app,"/registrations",sessions.issue(702))).status,302)

    async def test_summary_endpoint_requires_session_and_supports_classifier(self):
        sessions=Sessions()
        app=build_app(sessions=sessions)
        expected={"total":8,"counts":{"new":3,"classified":2,"none":2,"deferred":1}}
        manager=MagicMock()
        db=object()
        manager.__aenter__.return_value=db
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin",return_value=False), \
                patch("app.web.classification_app.async_session_factory",return_value=manager) as factory, \
                patch.object(service,"classification_summary",AsyncMock(return_value=expected)) as summary:
            denied=await self.request(app,"/api/classification/summary")
            self.assertEqual(denied.status,403)
            factory.assert_not_called()
            allowed=await self.request(app,"/api/classification/summary",sessions.issue(702))
            self.assertEqual(allowed.status,200)
            self.assertEqual(json.loads(allowed.text),expected)
            self.assertEqual(allowed.headers["Cache-Control"],"no-store")
            summary.assert_awaited_once_with(db,702)
