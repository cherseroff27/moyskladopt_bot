"""Общий кабинет: проверка подписи, ролей и HTTP-границ без сети."""
import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import patch

from aiohttp.test_utils import make_mocked_request

from app.web.classification_app import ASSETS, build_app
from app.web.classification_auth import Sessions, verify_login_widget

ORIGIN = "https://admin.example.test"
TOKEN = "unit-test-only"


def signed(actor=7001, when=None):
    data = {"id": actor, "auth_date": int(time.time()) if when is None else when,
            "first_name": "Test", "username": "unit_test"}
    check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    data["hash"] = hmac.new(hashlib.sha256(TOKEN.encode()).digest(), check.encode(),
                            hashlib.sha256).hexdigest()
    return data


class WidgetTests(unittest.TestCase):
    def test_signed_payload_and_malformed_payloads(self):
        with patch("app.web.classification_auth.require_classification_admin") as allowed:
            data = signed(when=1000)
            self.assertEqual(verify_login_widget(data, TOKEN, now=1050), 7001)
            allowed.assert_called_once_with(7001)
            for bad in [dict(data, id=7002), dict(data, id=True),
                        dict(data, hash="X" * 64), dict(data, extra="x"),
                        dict(data, first_name="Test\nlast_name=Other"),
                        None, [], {}, dict(data, auth_date="1000")]:
                with self.subTest(bad=bad), self.assertRaises(PermissionError):
                    verify_login_widget(bad, TOKEN, now=1050)
            for now in [999, 1121]:
                with self.assertRaises(PermissionError):
                    verify_login_widget(data, TOKEN, now=now)
            allowed.side_effect = PermissionError("not allowed")
            with self.assertRaises(PermissionError):
                verify_login_widget(data, TOKEN, now=1050)

    def test_replay_and_revocation(self):
        with patch("app.web.classification_auth.require_classification_admin"):
            sessions = Sessions()
            token = sessions.issue(7001, widget_proof="unit-proof")
            self.assertEqual(sessions.get(token), 7001)
            with self.assertRaises(PermissionError):
                sessions.issue(7001, widget_proof="unit-proof")
            sessions.revoke(token)
            with self.assertRaises(PermissionError):
                sessions.get(token)


class AdminWebTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, app, method, path, *, origin=None, cookie=None, data=None, remote="127.0.0.1"):
        headers = {"Host": "admin.example.test"}
        if origin is not None:
            headers["Origin"] = origin
        if cookie is not None:
            headers["Cookie"] = f"ecz_classify={cookie}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = make_mocked_request(method, path, headers=headers, app=app).clone(remote=remote)
        if data is not None:
            request._read_bytes = json.dumps(data).encode()
        match = await app.router.resolve(request)
        request._match_info = match
        return await app.middlewares[0](request, match.handler)

    def test_invalid_public_configuration(self):
        for origin in ["http://admin.example.test", "https://admin.example.test/path",
                       "https://user@admin.example.test", "https://localhost",
                       "https://admin.example.test?redirect=1"]:
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                build_app(token=TOKEN, public_origin=origin)
        with self.assertRaises(ValueError):
            build_app(public_origin=ORIGIN)
        with self.assertRaises(ValueError):
            build_app(token=TOKEN, widget_username="unit_test_bot")

    async def test_roles_and_routes(self):
        app = build_app()
        paths = {resource.canonical for resource in app.router.resources()}
        for path in ["/", "/classification", "/admin.js", "/admin.css", "/api/me",
                     "/api/logout", "/api/items/{item_id}", "/api/reset-all"]:
            self.assertIn(path, paths)
        self.assertEqual((await self.request(app, "GET", "/api/me")).status, 403)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", side_effect=lambda actor: actor == 7001):
            sessions = Sessions()
            app = build_app(sessions=sessions)
            for actor, role in [(7001, "administrator"), (7002, "classifier")]:
                response = await self.request(app, "GET", "/api/me", cookie=sessions.issue(actor))
                self.assertEqual(json.loads(response.text),
                                 {"actor": actor, "role": role, "can_reset": actor == 7001})
                self.assertEqual(response.headers["Cache-Control"], "no-store")
            existing = sessions.issue(7001)
            with patch("app.web.classification_auth.require_classification_admin", side_effect=PermissionError()):
                self.assertEqual((await self.request(app, "GET", "/api/me", cookie=existing)).status, 403)

    async def test_local_ticket_and_logout(self):
        sessions = Sessions()
        sessions.local_ticket = "one-time-ticket"
        app = build_app(sessions=sessions)
        app["local_actor"] = 7001
        with patch("app.web.classification_auth.require_classification_admin"):
            path = "/dev-login?ticket=one-time-ticket"
            self.assertEqual((await self.request(app, "GET", path, remote="192.0.2.1")).status, 403)
            response = await self.request(app, "GET", path)
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["Location"], "/")
            cookie = response.cookies["ecz_classify"]
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Strict")
            self.assertFalse(cookie["secure"])
            self.assertEqual((await self.request(app, "GET", path)).status, 403)
            response = await self.request(app, "POST", "/api/logout", origin="https://other.example",
                                          cookie=cookie.value, data={})
            self.assertEqual(response.status, 403)
            self.assertEqual(sessions.get(cookie.value), 7001)
            response = await self.request(app, "POST", "/api/logout", origin="http://admin.example.test",
                                          cookie=cookie.value, data={})
            self.assertEqual(response.status, 200)
            self.assertEqual(response.cookies["ecz_classify"]["max-age"], "0")
            with self.assertRaises(PermissionError):
                sessions.get(cookie.value)

    async def test_public_login_secure_cookie_and_origin(self):
        sessions = Sessions()
        sessions.local_ticket = "secret-ticket"
        app = build_app(sessions=sessions, token=TOKEN, public_origin=ORIGIN,
                        widget_username="unit_test_bot")
        self.assertEqual((await self.request(app, "GET", "/dev-login?ticket=secret-ticket")).status, 403)
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True):
            data = signed()
            for origin in [None, "http://admin.example.test", "https://other.example"]:
                response = await self.request(app, "POST", "/api/login-widget", origin=origin, data=data)
                self.assertEqual(response.status, 403)
            response = await self.request(app, "POST", "/api/login-widget", origin=ORIGIN, data=data)
            self.assertEqual(response.status, 200)
            self.assertTrue(response.cookies["ecz_classify"]["secure"])
            self.assertEqual(json.loads(response.text)["role"], "administrator")
            again = await self.request(app, "POST", "/api/login-widget", origin=ORIGIN, data=data)
            self.assertEqual(again.status, 403)
            cookie = response.cookies["ecz_classify"].value
            result = await self.request(app, "POST", "/api/logout", origin=ORIGIN, cookie=cookie, data={})
            self.assertTrue(result.cookies["ecz_classify"]["secure"])

    async def test_data_and_write_routes_require_session(self):
        app = build_app()
        for method, path in [("GET", "/api/businesses"), ("GET", "/api/queue"),
                             ("GET", "/api/items/123"), ("POST", "/api/items/123"),
                             ("GET", "/api/reset-preview"), ("POST", "/api/reset-all")]:
            response = await self.request(app, method, path, origin="http://admin.example.test", data={})
            self.assertEqual(response.status, 403)

    async def test_classification_page_requires_live_session(self):
        sessions = Sessions()
        app = build_app(sessions=sessions)
        blocked = await self.request(app, "GET", "/classification")
        self.assertEqual(blocked.status, 302)
        self.assertEqual(blocked.headers["Location"], "/")
        self.assertEqual(blocked.headers["Cache-Control"], "no-store")
        with patch("app.web.classification_auth.require_classification_admin"):
            token = sessions.issue(7001)
            page = await self.request(app, "GET", "/classification", cookie=token)
            self.assertEqual(page.status, 200)
            self.assertIn("Классификация товаров", page.text)
            self.assertIn('id="classification-section"', page.text)
            self.assertIn('id="logout"', page.text)
            self.assertIn('id="supply-nav"', page.text)
            sessions.revoke(token)
            blocked = await self.request(app, "GET", "/classification", cookie=token)
            self.assertEqual(blocked.status, 302)
            self.assertEqual(blocked.headers["Location"], "/")

    async def test_page_assets_have_content_fingerprints(self):
        sessions = Sessions()
        app = build_app(sessions=sessions)
        with patch("app.web.classification_auth.require_classification_admin"):
            token = sessions.issue(7001)
            for path, stem in [("/", "admin"), ("/classification", "classification")]:
                page = await self.request(app, "GET", path, cookie=token)
                self.assertEqual(page.status, 200)
                self.assertEqual(page.headers["Cache-Control"], "no-store")
                for suffix in ("css", "js"):
                    asset = f"{stem}.{suffix}"
                    version = hashlib.sha256((ASSETS / asset).read_bytes()).hexdigest()[:16]
                    self.assertIn(f'"/{asset}?v={version}"', page.text)
