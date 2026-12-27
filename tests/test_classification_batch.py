"""A4.1: проверка формы, границ доступа и групповых действий без внешней сети."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from aiohttp.test_utils import make_mocked_request

from app.services import product_classification_service as service
from app.web.classification_app import build_app
from app.web.classification_auth import Sessions


class FormTests(unittest.TestCase):
    def test_batch_form_normalizes_uuid_and_codes(self):
        uid=str(uuid4())
        versions,status,codes=service._batch_form([{"item_id":uid.upper(),"version":3}],"add",["cafe","cafe"])
        self.assertEqual((versions,status,codes),({uid:3},"classified",("cafe",)))

    def test_rejects_empty_oversized_duplicate_invalid_action_or_version(self):
        row={"item_id":str(uuid4()),"version":0}
        for items, action, codes in [
            ([], "add", ["cafe"]), ([row]*101,"add",["cafe"]), ([row,row],"add",["cafe"]),
            ([row],"add",[]), ([row],"none",["cafe"]), ([row],"replace",["cafe"]),
            ([dict(row,version=True)],"add",["cafe"]), ([dict(row,version=-1)],"deferred",[]),
            ([dict(row,item_id="bad")],"none",[]), ([dict(row,extra=True)],"add",["cafe"]),
            ([row],"add",["other"]), ([row],["add"],["cafe"]),
        ]:
            with self.subTest(items=items[:2],action=action,codes=codes),self.assertRaises(ValueError):
                service._batch_form(items,action,codes)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self):
        ids=sorted(str(uuid4()) for _ in range(2))
        views=[SimpleNamespace(item_id=ids[0],version=1,status="classified",business_codes=("cafe",),note="note",
                               in_catalog=True,is_working=True,archived=False),
               SimpleNamespace(item_id=ids[1],version=0,status="new",business_codes=(),note=None,
                               in_catalog=True,is_working=True,archived=False)]
        db=MagicMock()
        locks=MagicMock()
        locks.all.return_value=ids
        db.scalars=AsyncMock(return_value=locks)
        db.execute=AsyncMock()
        db.begin_nested.return_value.__aenter__.return_value=None
        items=[{"item_id":v.item_id,"version":v.version} for v in reversed(views)]
        return db,views,items

    async def test_preserves_notes_existing_baskets_and_lock_order(self):
        db,views,items=self.fixture()
        with patch.object(service,"require_classification_admin"),patch.object(service,"_views",return_value=views), \
                patch.object(service,"set_classification",AsyncMock(side_effect=[SimpleNamespace(version=2),SimpleNamespace(version=1)])) as write:
            result=await service.batch_classify(db,701,items=items,action="add",business_codes=["bakery"])
        self.assertEqual(result,{"selected":2,"changed":2,"unchanged":0})
        self.assertEqual(write.await_args_list[0].args[2],views[0].item_id)
        self.assertEqual(write.await_args_list[0].kwargs["business_codes"],("bakery","cafe"))
        self.assertEqual(write.await_args_list[0].kwargs["note"],"note")
        self.assertEqual(write.await_args_list[1].kwargs["business_codes"],("bakery",))
        db.begin_nested.return_value.__aexit__.assert_awaited_once()

    async def test_stale_and_protected_status_checked_before_any_write(self):
        db,views,items=self.fixture()
        with patch.object(service,"require_classification_admin"),patch.object(service,"_views",return_value=views), \
                patch.object(service,"set_classification",AsyncMock()) as write:
            with self.assertRaises(ValueError):
                await service.batch_classify(db,701,items=items,action="none",business_codes=[])
            items[0]["version"]=9
            with self.assertRaises(service.ClassificationConflict):
                await service.batch_classify(db,701,items=items,action="add",business_codes=["bakery"])
            write.assert_not_awaited()

    async def test_unauthorized_service_denied_before_any_db_access(self):
        db=MagicMock()
        with patch.object(service,"require_classification_admin",side_effect=PermissionError()):
            with self.assertRaises(PermissionError):
                await service.batch_classify(db,701,items=None,action=None,business_codes=None)
        db.begin_nested.assert_not_called()


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def request(self,app,token=None,origin="http://admin.example.test",body=None):
        headers={"Host":"admin.example.test","Origin":origin}
        if token:
            headers["Cookie"]=f"ecz_classify={token}"
        req=make_mocked_request("POST","/api/classification/batch",headers=headers,app=app)
        req._read_bytes=json.dumps(body).encode()
        match=await app.router.resolve(req)
        req._match_info=match
        return await app.middlewares[0](req,match.handler)

    async def test_http_permissions_origin_schema_and_transaction(self):
        sessions=Sessions()
        app=build_app(sessions=sessions)
        manager=MagicMock()
        db=MagicMock()
        manager.__aenter__.return_value=db
        payload={"items":[{"item_id":str(uuid4()),"version":0}],"action":"add","business_codes":["cafe"]}
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.async_session_factory",return_value=manager) as factory, \
                patch.object(service,"batch_classify",AsyncMock(return_value={"selected":1,"changed":1,"unchanged":0})) as batch:
            token=sessions.issue(702)
            self.assertEqual((await self.request(app,body=payload)).status,403)
            self.assertEqual((await self.request(app,token,origin="http://evil.example",body=payload)).status,403)
            self.assertEqual((await self.request(app,token,body=dict(payload,extra=True))).status,400)
            factory.assert_not_called()
            response=await self.request(app,token,body=payload)
            self.assertEqual(response.status,200)
            batch.assert_awaited_once_with(db,702,**payload)
            db.begin.return_value.__aexit__.assert_awaited_once()
            batch.side_effect=service.ClassificationConflict("stale")
            self.assertEqual((await self.request(app,token,body=payload)).status,409)
