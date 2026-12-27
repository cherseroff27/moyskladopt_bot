"""A6.1 UI assets and security contract (no network/DB/browser)."""
import hashlib
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from app.web.classification_app import ASSETS, build_app
from app.web.classification_auth import Sessions

ASSET_NAMES = ("vendor-gsap-3.13.0.min.js", "vendor-animate-4.1.1.min.css",
               "vendor-lucide-icons.js", "experience.css", "experience.js")


class ExperienceAssetsTests(unittest.IsolatedAsyncioTestCase):
    async def get(self, app, path, cookie=None):
        headers = {"Host": "admin.example.test"}
        if cookie:
            headers["Cookie"] = f"ecz_classify={cookie}"
        req = make_mocked_request("GET", path, headers=headers, app=app)
        match = await app.router.resolve(req)
        req._match_info = match
        return await app.middlewares[0](req, match.handler)

    async def test_vendors_are_local_versioned_routes_without_weaker_csp(self):
        app = build_app()
        page = await self.get(app, "/")
        csp = page.headers["Content-Security-Policy"]
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("unsafe-eval", csp)
        for name in ASSET_NAMES:
            with self.subTest(asset=name):
                sha = hashlib.sha256((ASSETS / name).read_bytes()).hexdigest()[:16]
                self.assertIn(f'"/{name}?v={sha}"', page.text)
                res = await self.get(app, "/" + name)
                self.assertEqual(res.status, 200)
                self.assertEqual(res.headers["X-Content-Type-Options"], "nosniff")
                self.assertTrue(res.headers["Content-Type"].startswith(
                    "text/css" if name.endswith(".css") else "text/javascript"))

    async def test_classifier_experience_only_after_authorization(self):
        sessions = Sessions()
        app = build_app(sessions=sessions)
        self.assertEqual((await self.get(app, "/classification")).status, 302)
        with patch("app.web.classification_auth.require_classification_admin"):
            token = sessions.issue(701)
            page = await self.get(app, "/classification", token)
            self.assertEqual(page.status, 200)
            for tag in ("class-ring", "class-effects", "class-feedback", "single-count",
                        "batch-basket-count", "batch-drag", "class-workbench"):
                self.assertEqual(page.text.count(f'id="{tag}"'), 1)
            self.assertNotIn('id="class-ring"', (await self.get(app, "/")).text)

    async def test_no_arbitrary_file_route(self):
        app = build_app()
        for path in ("/LICENSE-lucide.txt", "/classification_app.py"):
            with self.subTest(path=path), self.assertRaises(web.HTTPNotFound):
                await self.get(app, path)

    def test_motion_bundles_versions_and_licenses(self):
        self.assertIn("GSAP 3.13.0", (ASSETS / ASSET_NAMES[0]).read_text(encoding="utf-8")[:500])
        self.assertIn("Version - 4.1.1", (ASSETS / ASSET_NAMES[1]).read_text(encoding="utf-8")[:500])
        for file in ("LICENSE-animate-css.txt", "LICENSE-lucide.txt"):
            self.assertTrue((ASSETS / file).read_text(encoding="utf-8").strip())
        self.assertIn("prefers-reduced-motion", (ASSETS / "experience.js").read_text(encoding="utf-8"))
