"""D6.1: exclusively local synthetic responses; no real service credentials."""
import io
import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

import httpx
from app import production_image_check as images
from app.production_moysklad import API, ROOT

ITEM = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
TOKEN = "fixture-only-not-real-moysklad-token"
ENV = {"ECZ_PRODUCTION_MODE": "runtime", images.MODE: "read-only"}
COLLECTION = f"{ROOT}/entity/product/{ITEM}/images"
DOWNLOAD = f"{API}{ROOT}/download/{OTHER}"
REMOTE = "https://cdn.example.org/object?signature=do-not-log"
BASE = Path(__file__).resolve().parents[1]


def png():
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGBA", (320, 200), (0, 0, 0, 0)).save(out, "PNG")
    return out.getvalue()


def assortment(size=1, href=API + COLLECTION):
    return {"rows": [{"id": ITEM, "images": {"meta": {"href": href, "size": size}}}]}


def collection(size=1):
    return {"rows": [{"meta": {"downloadHref": DOWNLOAD}}] if size else [],
            "meta": {"size": size}}


class EnvironmentTests(unittest.TestCase):
    def test_check_without_token(self):
        self.assertEqual(images.validate_environment("check", 5, None, ENV), (None, frozenset()))

    def test_preview_requires_token(self):
        with self.assertRaisesRegex(images.ImageCheckError.__bases__[0], "токен"):
            images.validate_environment("preview", 5, None, ENV)

    def test_check_rejects_token(self):
        with self.assertRaises(images.ImageCheckError):
            images.validate_environment("check", 5, None, {**ENV, "MOYSKLAD_TOKEN": TOKEN})

    def test_mode_and_secrets(self):
        for env in ({}, {**ENV, "BOT_TOKEN": TOKEN}, {**ENV, "PRODUCT_THUMBNAIL_UPLOAD_TOKEN": TOKEN}):
            with self.subTest(env=env), self.assertRaises(images.ImageCheckError):
                images.validate_environment("check", 5, None, env)

    def test_bounded_sample(self):
        for limit in (0, 11, True):
            with self.subTest(limit=limit), self.assertRaises(images.ImageCheckError):
                images.validate_environment("check", limit, None, ENV)

    def test_query_validation(self):
        for query in ("", " ", "a" * 81, "foo\nbar"):
            with self.subTest(query=query), self.assertRaises(images.ImageCheckError):
                images.validate_environment("check", 1, query, ENV)

    def test_exact_host_allowlist(self):
        self.assertEqual(images.parse_hosts("CDN.example.org"), frozenset({"cdn.example.org"}))
        for raw in ("*.example.org", "https://cdn.example.org", "127.0.0.1", "a.local", "a.example:443"):
            with self.subTest(raw=raw), self.assertRaises(images.ImageCheckError):
                images.parse_hosts(raw)

    def test_bad_links(self):
        for link in ("http://example.org/a", "https://user:pass@example.org/a", "https://a.org:80/a",
                     "https://127.0.0.1/a", "https://[::1]/a", "https://a.org/a#x", "https://a.org/ a",
                     "https://a.org\\evil.com/a"):
            with self.subTest(link=link), self.assertRaises(images.ImageCheckError):
                images.safe_url(link)

    def test_download_url_boundary(self):
        self.assertEqual(images.api_download(DOWNLOAD), DOWNLOAD)
        for link in (API + "/entity/product", "https://api.moysklad.ru.evil.org" + ROOT + "/download/a", API + ROOT + "/download/../x"):
            with self.subTest(link=link), self.assertRaises(images.ImageCheckError):
                images.api_download(link)

    def test_compose_is_one_shot(self):
        source = (BASE / "deploy/production/compose.images-check.yml").read_text()
        for value in ('restart: "no"', 'read_only: true', 'PRODUCT_THUMBNAIL_UPLOAD_TOKEN: ""',
                      'BOT_TOKEN: ""', 'profiles: ["images-check"]'):
            self.assertIn(value, source)
        self.assertNotIn("volumes:", source)
        self.assertNotIn("ports:", source)


class PillowTests(unittest.TestCase):
    def test_synthetic(self):
        images.synthetic_check()

    def test_valid_jpeg(self):
        from PIL import Image
        thumb = images.make_thumbnail(png())
        self.assertLessEqual(len(thumb), images.MAX_THUMB)
        with Image.open(io.BytesIO(thumb)) as image:
            self.assertEqual((image.format, image.size), ("JPEG", (160, 100)))

    def test_invalid_images(self):
        for data in (b"", b"not an image", b"\x89PNG\r\n\x1a\n" + b"bad"):
            with self.subTest(data=data), self.assertRaises(images.ImageCheckError):
                images.make_thumbnail(data)

    def test_static_webp_transparency_to_jpeg(self):
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGBA", (320, 200), (0, 0, 0, 0)).save(out, "WEBP", lossless=True)
        result = images.make_thumbnail(out.getvalue())
        with Image.open(io.BytesIO(result)) as photo:
            photo.load()
            self.assertEqual((photo.format, photo.size), ("JPEG", (160, 100)))
            self.assertEqual(photo.getpixel((0, 0)), (255, 255, 255))
        self.assertLessEqual(len(result), images.MAX_THUMB)

    def test_webp_invalid_payload_refused(self):
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGB", (320, 200)).save(out, "WEBP")
        valid = out.getvalue()
        for data in (valid[:12], b"RIFF\x00\x00\x00\x00WAVE", b"<html>bad</html>"):
            with self.subTest(data=data), self.assertRaises(images.ImageCheckError):
                images.make_thumbnail(data)
        with patch.object(images, "MAX_BYTES", len(valid) - 1), self.assertRaises(images.ImageCheckError):
            images.make_thumbnail(valid)
        with patch.object(images, "MAX_PIXELS", 500), self.assertRaisesRegex(images.ImageCheckError, "пикселей"):
            images.make_thumbnail(valid)

    def test_animated_webp_refused(self):
        from PIL import Image
        out = io.BytesIO()
        Image.new("RGB", (40, 40), "red").save(
            out, "WEBP", save_all=True, append_images=[Image.new("RGB", (40, 40), "blue")], duration=100)
        with self.assertRaisesRegex(images.ImageCheckError, "Анимированный"):
            images.make_thumbnail(out.getvalue())

    def test_pixel_limit(self):
        with patch.object(images, "MAX_PIXELS", 500):
            with self.assertRaisesRegex(images.ImageCheckError, "пикселей"):
                images.make_thumbnail(png())


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.card = assortment()
        self.gallery = collection()
        self.requests = []
        self.override = {}
        self.resolve = AsyncMock()

    def handler(self, r):
        self.requests.append(r)
        if str(r.url) in self.override:
            return self.override[str(r.url)]
        if r.url.path == ROOT + "/entity/assortment":
            return httpx.Response(200, json=self.card)
        if r.url.path == COLLECTION:
            return httpx.Response(200, json=self.gallery)
        if str(r.url) == DOWNLOAD:
            if (r.headers.get("Accept") != "application/json;charset=utf-8"
                    or r.headers.get("Accept-Encoding") != "gzip"):
                return httpx.Response(415)
            return httpx.Response(200, content=png())
        if str(r.url) == REMOTE:
            return httpx.Response(200, content=png())
        if str(r.url) == images.STORE:
            return httpx.Response(204, headers={"X-ECZ-Thumbnail-Store": "1"})
        raise AssertionError("Unexpected request")

    def client(self, api=False):
        return httpx.AsyncClient(base_url=API if api else "",
                                 headers={"Authorization": f"Bearer {TOKEN}"} if api else {},
                                 transport=httpx.MockTransport(self.handler), follow_redirects=False, trust_env=False)

    async def get_first(self):
        async with self.client(api=True) as client:
            return await images.first_image(client, ITEM)

    async def fetch(self, hosts=frozenset()):
        async with self.client() as client:
            return await images.download_image(client, DOWNLOAD, TOKEN, hosts, resolve=self.resolve)

    async def test_first_image(self):
        self.assertEqual(await self.get_first(), DOWNLOAD)
        self.assertEqual([r.method for r in self.requests], ["GET", "GET"])
        self.assertEqual(self.requests[1].url.params["limit"], "1")

    async def test_confirmed_empty(self):
        self.card = assortment(0)
        self.gallery = collection(0)
        self.assertIsNone(await self.get_first())
        self.assertEqual(len(self.requests), 2)

    async def test_missing_metadata_not_empty(self):
        self.card = {"rows": [{"id": ITEM}]}
        with self.assertRaisesRegex(images.ImageCheckError, "не подтверждено"):
            await self.get_first()

    async def test_missing_card_not_empty(self):
        self.card = {"rows": []}
        with self.assertRaises(images.ImageCheckError):
            await self.get_first()

    async def test_foreign_collection_refused(self):
        self.card = assortment(href=API + COLLECTION.replace(ITEM, OTHER))
        with self.assertRaises(images.ImageCheckError):
            await self.get_first()
        self.assertEqual(len(self.requests), 1)

    async def test_changed_collection_refused(self):
        self.gallery = collection(0)
        with self.assertRaises(images.ImageCheckError):
            await self.get_first()

    async def test_unapproved_redirect_not_followed(self):
        self.override[DOWNLOAD] = httpx.Response(302, headers={"Location": REMOTE})
        with self.assertRaisesRegex(images.ImageCheckError, "cdn.example.org") as error:
            await self.fetch()
        self.assertNotIn("signature", str(error.exception))
        self.assertEqual(len(self.requests), 1)
        self.resolve.assert_not_called()

    async def test_approved_redirect_has_no_token(self):
        self.override[DOWNLOAD] = httpx.Response(302, headers={"Location": REMOTE})
        self.assertEqual(await self.fetch({"cdn.example.org"}), png())
        self.assertEqual(self.requests[0].headers["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("Authorization", self.requests[1].headers)
        self.assertEqual(self.requests[0].headers["Accept"], "application/json;charset=utf-8")
        self.assertEqual(self.requests[0].headers["Accept-Encoding"], "gzip")
        self.assertEqual(self.requests[1].headers["Accept"], "image/*")
        self.assertEqual(self.requests[1].headers["Accept-Encoding"], "identity")
        self.resolve.assert_awaited_once_with("cdn.example.org")

    async def test_direct_download_negotiates_json_api(self):
        self.assertEqual(await self.fetch(), png())
        request = self.requests[0]
        self.assertEqual(request.headers["Accept"], "application/json;charset=utf-8")
        self.assertEqual(request.headers["Accept-Encoding"], "gzip")
        self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")

    async def test_api_http_error_has_stage_without_body(self):
        self.override[DOWNLOAD] = httpx.Response(415, text="private-error-must-not-log")
        with self.assertRaisesRegex(images.ImageCheckError, "через API МойСклад: HTTP 415") as error:
            await self.fetch()
        self.assertNotIn("private-error", str(error.exception))

    async def test_storage_http_error_has_stage_without_body(self):
        self.override[DOWNLOAD] = httpx.Response(302, headers={"Location": REMOTE})
        self.override[REMOTE] = httpx.Response(415, text="private-error-must-not-log")
        with self.assertRaisesRegex(images.ImageCheckError, "из хранилища: HTTP 415") as error:
            await self.fetch({"cdn.example.org"})
        self.assertNotIn("private-error", str(error.exception))
        self.assertNotIn("signature", str(error.exception))

    async def test_compressed_final_body_still_refused(self):
        import gzip
        self.override[DOWNLOAD] = httpx.Response(
            200, headers={"Content-Encoding": "gzip"}, content=gzip.compress(png()))
        with self.assertRaisesRegex(images.ImageCheckError, "кодирование"):
            await self.fetch()

    async def test_private_redirect_refused(self):
        self.override[DOWNLOAD] = httpx.Response(302, headers={"Location": "https://127.0.0.1/x"})
        with self.assertRaises(images.ImageCheckError):
            await self.fetch()
        self.assertEqual(len(self.requests), 1)

    async def test_dns_private_refused(self):
        with patch("asyncio.BaseEventLoop.getaddrinfo", new=AsyncMock(return_value=[
            (2, 1, 6, "", ("127.0.0.1", 443))])):
            with self.assertRaises(images.ImageCheckError):
                await images.public_dns("cdn.example.org")

    async def test_oversized_download(self):
        self.override[DOWNLOAD] = httpx.Response(200, content=b"abcd")
        with patch.object(images, "MAX_BYTES", 3):
            with self.assertRaises(images.ImageCheckError):
                await self.fetch()

    async def test_length_mismatch(self):
        self.override[DOWNLOAD] = httpx.Response(200, headers={"Content-Length":"4"}, content=b"abc")
        with self.assertRaisesRegex(images.ImageCheckError, "Неполный"):
            await self.fetch()

    async def test_redirect_loop_bounded(self):
        self.override[DOWNLOAD] = httpx.Response(302, headers={"Location": DOWNLOAD})
        with self.assertRaises(images.ImageCheckError):
            await self.fetch()
        self.assertEqual(len(self.requests), 4)

    async def test_health_marker_required(self):
        self.override[images.STORE] = httpx.Response(204)
        async with self.client() as client:
            with self.assertRaises(images.ImageCheckError):
                await images.store_health(client)

    async def test_full_probe(self):
        lines = []
        async with self.client(True) as api, self.client() as media:
            await images.probe(api, media, [ITEM], TOKEN, frozenset(), emit=lines.append)
        self.assertEqual(len(self.requests), 4)
        self.assertNotIn("Authorization", self.requests[0].headers)
        self.assertIn("Фото: 1", lines[-1])
        self.assertNotIn(TOKEN, "\n".join(lines))
        self.assertTrue(all(r.method == "GET" for r in self.requests))

    async def test_all_empty_not_success(self):
        self.card = assortment(0)
        self.gallery = collection(0)
        async with self.client(True) as api, self.client() as media:
            with self.assertRaises(images.ImageCheckError):
                await images.probe(api, media, [ITEM], TOKEN, frozenset(), emit=lambda _: None)
