"""D4: production web activation, auth, proxy boundary and staged read-only actions."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlencode, parse_qsl

from app import production_web as runtime


class WebRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def test_activation_is_independent_of_polling(self):
        for env in ({}, {"ECZ_BOT_ACTIVATION": "enable-public-polling"},
                    {"ECZ_WEB_ACTIVATION": "true"}):
            with self.assertRaises(runtime.WebRuntimeError):
                runtime.require_activation(env)
        runtime.require_activation({"ECZ_WEB_ACTIVATION": runtime.ACTIVATION})

    async def test_unarmed_serve_refuses_before_importing_live_settings(self):
        with patch.dict(os.environ, {"ECZ_WEB_ACTIVATION": "disabled"}), \
                patch.object(runtime, "assert_runtime_url") as db:
            with self.assertRaises(runtime.WebRuntimeError):
                await runtime.run(live=True)
            db.assert_not_called()

    async def test_preflight_has_no_real_credentials_or_live_listener(self):
        engine = SimpleNamespace(url=object(), dispose=AsyncMock())
        settings = SimpleNamespace()
        with patch.dict(sys.modules, {
            "app.core.config": SimpleNamespace(settings=settings),
            "app.db.database": SimpleNamespace(engine=engine),
        }), patch.object(runtime, "assert_runtime_url"), \
                patch.object(runtime, "assert_no_external_credentials") as guard, \
                patch.object(runtime, "check_database", AsyncMock(return_value=["head"])), \
                patch.object(runtime, "verify_http", AsyncMock()) as http, \
                patch.object(runtime, "serve_http", AsyncMock()) as serve, \
                patch.object(runtime, "verify_telegram", AsyncMock()) as telegram:
            await runtime.run()
        guard.assert_called_once_with(settings)
        http.assert_awaited_once_with()
        serve.assert_not_awaited()
        telegram.assert_not_awaited()
        engine.dispose.assert_awaited_once()

    async def test_live_requires_verified_schema_and_telegram_before_serving(self):
        engine = SimpleNamespace(url=object(), dispose=AsyncMock())
        settings = SimpleNamespace(bot_token="unit-only")
        bot = MagicMock()
        async_bot = MagicMock()
        async_bot.__aenter__.return_value = bot
        order = []

        async def db(_engine):
            order.append("db")

        async def telegram(_bot, bot_id):
            self.assertIs(_bot, bot)
            self.assertEqual(bot_id, 123)
            order.append("telegram")
            return 0

        async def serve(app):
            self.assertEqual(app, "web-app")
            order.append("http")

        with patch.dict(sys.modules, {
            "app.core.config": SimpleNamespace(settings=settings),
            "app.db.database": SimpleNamespace(engine=engine),
            "aiogram": SimpleNamespace(Bot=MagicMock(return_value=async_bot)),
        }), patch.dict(os.environ, {"ECZ_WEB_ACTIVATION": runtime.ACTIVATION}), \
                patch.object(runtime, "assert_runtime_url"), \
                patch.object(runtime, "validate_configuration", return_value=(123,{1},{2})), \
                patch.object(runtime, "check_database", side_effect=db), \
                patch.object(runtime, "verify_telegram", side_effect=telegram), \
                patch.object(runtime, "create_app", return_value="web-app") as create, \
                patch.object(runtime, "serve_http", side_effect=serve):
            await runtime.run(live=True)
        self.assertEqual(order, ["db","telegram","http"])
        create.assert_called_once_with("unit-only")
        engine.dispose.assert_awaited_once()

    def test_compose_keeps_web_private_and_separate_from_polling(self):
        source = (Path(__file__).resolve().parents[1] /
                  "deploy/production/compose.web.yml").read_text(encoding="utf-8")
        self.assertNotIn("\n    ports:", source)
        self.assertIn('profiles: ["web-live"]', source)
        self.assertIn("ECZ_WEB_ACTIVATION:-disabled", source)
        self.assertIn('MOYSKLAD_TOKEN: ""', source)
        self.assertIn('PRODUCT_THUMBNAIL_UPLOAD_TOKEN: ""', source)
        self.assertIn('aliases: ["ecz-admin-web"]', source)
        self.assertIn("external: true", source)
        self.assertIn("read_only: true", source)
        self.assertNotIn("enable-public-polling", source)


def signed_init(token, actor=7001, extra=None):
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": actor})}
    fields.update(extra or {})
    key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    canonical = "\n".join(f"{k}={v}" for k,v in sorted(fields.items()))
    fields["hash"] = hmac.new(key, canonical.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class WebHTTPTests(unittest.IsolatedAsyncioTestCase):
    TOKEN = "unit-only"

    def app(self, sessions=None, *, production_images=False):
        from app.web.classification_app import build_app
        return build_app(sessions=sessions, token=self.TOKEN, public_origin=runtime.PUBLIC_ORIGIN,
                         widget_username=runtime.BOT_USERNAME, external_reads_enabled=False,
                         client_actions_enabled=False, production_images=production_images)

    async def request(self, app, method, path, *, host=runtime.PUBLIC_HOST,
                      origin=runtime.PUBLIC_ORIGIN, cookie=None, data=None, state_cookie=None):
        from aiohttp.test_utils import make_mocked_request
        headers = {"Host":host, "Origin":origin}
        cookies = []
        if cookie:
            cookies.append(f"ecz_classify={cookie}")
        if state_cookie:
            cookies.append(f"__Host-ecz-login-state={state_cookie}")
        if cookies:
            headers["Cookie"] = "; ".join(cookies)
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = make_mocked_request(method, path, headers=headers, app=app)
        if data is not None:
            request._read_bytes = json.dumps(data).encode()
        match = await app.router.resolve(request)
        request._match_info = match
        return await app.middlewares[0](request, match.handler)

    async def test_host_and_health_security(self):
        app = self.app()
        response = await self.request(app, "GET", "/health")
        self.assertEqual(response.status, 204)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertEqual(response.headers["Strict-Transport-Security"], "max-age=31536000")
        self.assertEqual((await self.request(app,"GET","/health",host="evil.example")).status,403)

    async def test_public_login_config_and_local_login_denied(self):
        from app.web.classification_auth import Sessions
        sessions = Sessions()
        sessions.local_ticket = "unit-ticket"
        app = self.app(sessions)
        response = await self.request(app,"GET","/api/login-config")
        self.assertEqual(json.loads(response.text),
                         {"telegram":True,"widget_username":runtime.BOT_USERNAME,"local":False})
        self.assertEqual((await self.request(app,"GET","/dev-login?ticket=unit-ticket")).status,403)
        self.assertEqual((await self.request(app,"GET","/api/me")).status,403)

    async def test_widget_redirect_is_bound_to_browser_and_rejects_replay(self):
        from app.web.classification_auth import Sessions
        sessions = Sessions()
        app = self.app(sessions)
        invalid = await self.request(app,"POST","/api/login-widget/start",
                                     origin="https://evil.example",data={})
        self.assertEqual(invalid.status,403)
        started = await self.request(app,"POST","/api/login-widget/start",data={})
        self.assertEqual(started.status,200)
        state = started.cookies["__Host-ecz-login-state"]
        self.assertTrue(state["secure"])
        self.assertTrue(state["httponly"])
        self.assertEqual(state["samesite"], "Lax")
        url = json.loads(started.text)["auth_url"]
        self.assertEqual(url,runtime.PUBLIC_ORIGIN+"/auth/telegram/"+state.value)
        path = url.removeprefix(runtime.PUBLIC_ORIGIN)
        data = {"id":7001,"auth_date":int(time.time()),"first_name":"Тест"}
        canonical = "\n".join(f"{key}={value}" for key,value in sorted(data.items()))
        data["hash"] = hmac.new(hashlib.sha256(self.TOKEN.encode()).digest(),
                                canonical.encode(),hashlib.sha256).hexdigest()
        callback = path+"?"+urlencode(data)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin",return_value=True):
            for wrong in (None,"x"*43):
                failure = await self.request(app,"GET",callback,state_cookie=wrong)
                self.assertEqual(failure.headers["Location"],"/?login_error=1")
                self.assertNotIn("ecz_classify",failure.cookies)
            duplicate = await self.request(app,"GET",callback+"&id=7001",state_cookie=state.value)
            self.assertEqual(duplicate.headers["Location"],"/?login_error=1")
            old = sessions.issue(7001)
            success = await self.request(app,"GET",callback,state_cookie=state.value,cookie=old)
            self.assertEqual(success.status,303)
            self.assertEqual(success.headers["Location"],"/")
            self.assertEqual(success.cookies["__Host-ecz-login-state"]["max-age"],"0")
            self.assertTrue(success.cookies["ecz_classify"]["secure"])
            self.assertEqual(sessions.get(success.cookies["ecz_classify"].value),7001)
            with self.assertRaises(PermissionError):
                sessions.get(old)
            replay = await self.request(app,"GET",callback,state_cookie=state.value)
            self.assertEqual(replay.headers["Location"],"/?login_error=1")
            self.assertNotIn("ecz_classify",replay.cookies)

    async def test_mini_app_login_replay_and_cookie_rotation(self):
        from app.web.classification_auth import Sessions
        sessions = Sessions()
        app = self.app(sessions)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True):
            old = sessions.issue(7001)
            raw = signed_init(self.TOKEN)
            login = await self.request(app,"POST","/api/login",cookie=old,data={"init_data":raw})
            self.assertEqual(login.status,200)
            cookie = login.cookies["ecz_classify"]
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Strict")
            self.assertNotEqual(cookie.value,old)
            with self.assertRaises(PermissionError):
                sessions.get(old)
            reordered = urlencode(list(reversed(parse_qsl(raw))))
            replay = await self.request(app,"POST","/api/login",data={"init_data":reordered})
            self.assertEqual(replay.status,403)
            self.assertEqual(sessions.get(cookie.value),7001)

    def test_malformed_mini_app_signed_data_rejected(self):
        from app.web.classification_auth import verify_init_data
        with patch("app.web.classification_auth.require_classification_admin"):
            for raw in (signed_init(self.TOKEN, actor=True),
                        signed_init(self.TOKEN,actor="7001"),
                        signed_init(self.TOKEN,extra={"query_id":"first\nsecond"})):
                with self.assertRaises(PermissionError):
                    verify_init_data(raw,self.TOKEN)

    async def test_client_mutations_and_external_reads_denied_before_service_call(self):
        from app.web.classification_auth import Sessions
        sessions = Sessions()
        app = self.app(sessions)
        paths = [
            ("POST","/api/registrations/1/decision"),
            ("POST","/api/registrations/counterparties/search"),
            ("GET","/api/registrations/counterparties/00000000-0000-0000-0000-000000000001"),
            ("POST","/api/supply-requests/1/status"),
        ]
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.registrations_api.async_session_factory") as reg_db, \
                patch("app.web.supply_requests_api.async_session_factory") as supply_db, \
                patch("app.web.registrations_api.search_counterparties") as search, \
                patch("app.web.registrations_api.get_counterparty") as preview:
            cookie = sessions.issue(7001)
            for method,path in paths:
                self.assertEqual((await self.request(app,method,path,data={})).status,403)
                self.assertEqual((await self.request(app,method,path,cookie=cookie,data={})).status,503)
            for mock in (reg_db,supply_db,search,preview):
                mock.assert_not_called()
            self.assertEqual((await self.request(app,"POST",paths[0][1],cookie=cookie,
                                                origin="https://evil.example",data={})).status,403)

    async def test_classification_write_still_requires_session(self):
        response = await self.request(self.app(),"POST","/api/classification/batch",data={})
        self.assertEqual(response.status,403)


    async def test_production_photo_routes_enforce_session_and_working_catalog(self):
        from app.web.classification_auth import Sessions
        from app.web import classification_app
        from app.services import production_image_reader as reader
        sessions = Sessions()
        app = self.app(sessions, production_images=True)
        item_id = "00000000-0000-4000-8000-000000000001"
        digest = "a" * 64
        path = f"/api/items/{item_id}/photos/{digest}"
        item = SimpleNamespace(item_id=item_id, in_catalog=True, is_working=True, archived=False)
        db = MagicMock()
        db.return_value.__aenter__.return_value = MagicMock()
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch.object(classification_app, "async_session_factory", db), \
                patch.object(classification_app.service, "get_classification", AsyncMock(return_value=item)), \
                patch.object(reader, "read_original", return_value=reader.Photo(b"webp", "product.webp", digest)) as photo:
            cookie = sessions.issue(7001)
            self.assertEqual((await self.request(app, "GET", path)).status, 403)
            photo.assert_not_called()
            response = await self.request(app, "GET", path, cookie=cookie)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "image/webp")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.body, b"webp")
            photo.assert_called_once_with(item_id, digest)
            photo.return_value = None
            self.assertEqual((await self.request(app, "GET", path, cookie=cookie)).status, 404)
            photo.reset_mock()
            item.archived = True
            self.assertEqual((await self.request(app, "GET", path, cookie=cookie)).status, 400)
            photo.assert_not_called()

    async def test_production_image_status_only_for_admin(self):
        from app.web.classification_auth import Sessions
        from app.web import classification_app
        from app.services import production_image_reader as reader
        sessions = Sessions()
        app = self.app(sessions, production_images=True)
        data = {"status": "unknown", "counts": None, "finished_at": None}
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch.object(classification_app, "is_admin", return_value=False) as admin, \
                patch.object(classification_app, "system_snapshot", AsyncMock(return_value={})) as snapshot, \
                patch.object(reader, "status_snapshot", return_value=data) as status:
            cookie = sessions.issue(7001)
            path = "/api/system/status"
            self.assertEqual((await self.request(app, "GET", path, cookie=cookie)).status, 403)
            status.assert_not_called()
            snapshot.assert_not_awaited()
            admin.return_value = True
            response = await self.request(app, "GET", path, cookie=cookie)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text)["production_images"], data)
