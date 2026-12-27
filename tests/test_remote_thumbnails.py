"""Проверка хранилища и доставки миниатюр без реальных Telegram/МойСклад/VPS."""
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from app.integrations import product_image_store as store, product_thumbnails as thumbs
from app.integrations import product_thumbnail_publish as publisher
from app.integrations.moysklad.product_images import ProductImage

try:
    from PIL import Image
except ImportError:
    Image = None
else:
    from deploy.thumbnail_store import host

ITEM = str(UUID(int=29))
BASE = "https://media.example.org/ecz-thumbnails"
TOKEN = "test_" + "x" * 40


def photo(color):
    data = io.BytesIO()
    Image.new("RGB", (640, 480), color).save(data, format="PNG")
    return ProductImage(data.getvalue(), "product.png")


@unittest.skipIf(Image is None, "Для миниатюр нужен опциональный Pillow")
class RemoteThumbnailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        config = SimpleNamespace(moysklad_token="account", bot_token="123:token",
                                 product_thumbnail_mode="remote", product_thumbnail_base_url=BASE)
        for module, name, value in ((store, "ROOT", self.root / "local"),
                                    (store, "settings", config), (thumbs, "settings", config)):
            guard = patch.object(module, name, value)
            guard.start()
            self.addCleanup(guard.stop)
        self.app = host.build_app(self.root / "remote", TOKEN)
        self.handlers = {route.method: route.handler for route in self.app.router.routes()
                         if "item_id" in str(route.resource)}
        self.requests = []

    async def request(self, method, digest=None, content=b"", token=TOKEN):
        path = "/" + ITEM + ("/" + digest + ".jpg" if digest is not None else "")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "image/jpeg"}
        match = {"item_id": ITEM}
        if digest is not None:
            match["digest"] = digest
        req = make_mocked_request(method, path, headers=headers, match_info=match)
        req._read_bytes = content
        return await self.handlers[method](req)

    async def transport(self, request):
        path = request.url.path.removeprefix("/ecz-thumbnails/")
        item, _, filename = path.partition("/")
        self.assertEqual(item, ITEM)
        digest = filename.removesuffix(".jpg") if filename else None
        self.assertNotIn(TOKEN, str(request.url))
        self.requests.append(request)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        try:
            response = await self.request(request.method, digest, request.content, token)
        except web.HTTPException as exc:
            response = exc
        return httpx.Response(response.status, headers=response.headers, content=response.body or b"")

    async def test_publish_replace_delete_and_no_original_on_server(self):
        original = photo("red")
        store.save_gallery(ITEM, (original, photo("green")))
        digest = store.image_digest(ITEM)
        self.assertTrue(publisher.publish_needed(ITEM, BASE))
        self.assertIsNone(thumbs.thumbnail_url(ITEM))
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.transport)) as client:
            self.assertTrue(await publisher.publish_one(ITEM, BASE, TOKEN, client))
            self.assertEqual(thumbs.thumbnail_url(ITEM), f"{BASE}/{ITEM}/{digest}.jpg")
            self.assertFalse(publisher.publish_needed(ITEM, BASE))
            published = await self.request("GET", digest, token="")
            self.assertEqual(published.content_type, "image/jpeg")
            self.assertNotEqual(published.body, original.content)
            with Image.open(io.BytesIO(published.body)) as image:
                self.assertEqual(image.size, (160, 120))
            store.save_gallery(ITEM, (photo("blue"),))
            changed = store.image_digest(ITEM)
            self.assertNotEqual(changed, digest)
            self.assertIsNone(thumbs.thumbnail_url(ITEM))
            self.assertTrue(await publisher.publish_one(ITEM, BASE, TOKEN, client))
            self.assertEqual(thumbs.thumbnail_url(ITEM), f"{BASE}/{ITEM}/{changed}.jpg")
            with self.assertRaises(web.HTTPNotFound):
                await self.request("GET", digest)
            store.save_gallery(ITEM, ())
            self.assertTrue(publisher.publish_needed(ITEM, BASE))
            self.assertTrue(await publisher.publish_one(ITEM, BASE, TOKEN, client))
            self.assertIsNone(thumbs.thumbnail_url(ITEM))
            with self.assertRaises(web.HTTPNotFound):
                await self.request("GET", changed)
            self.assertFalse(publisher.publish_needed(ITEM, BASE))
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(list((self.root / "remote").rglob("*.jpg")), [])

    async def test_unauthorized_or_invalid_upload_cannot_replace(self):
        image = photo("red")
        digest = hashlib.sha256(image.content).hexdigest()
        jpeg = thumbs.resize_thumbnail(image.content)
        with self.assertRaises(web.HTTPUnauthorized):
            await self.request("PUT", digest, jpeg, token="wrong")
        with self.assertRaises(web.HTTPBadRequest):
            await self.request("PUT", digest, image.content)  # исходный PNG
        with self.assertRaises(web.HTTPNotFound):
            await self.request("PUT", "../a", jpeg)
        await self.request("PUT", digest, jpeg)
        with self.assertRaises(web.HTTPUnauthorized):
            await self.request("DELETE", token="wrong")
        out = await self.request("GET", digest, token="")
        self.assertEqual(out.body, jpeg)

    async def test_bad_reply_does_not_confirm_or_expose_link(self):
        store.save_gallery(ITEM, (photo("red"),))
        for status in (200, 302, 401, 503, 204):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda request: httpx.Response(status))) as client:
                with self.assertRaises(RuntimeError):
                    await publisher.publish_one(ITEM, BASE, TOKEN, client)
            self.assertIsNone(thumbs.thumbnail_url(ITEM))
            self.assertTrue(publisher.publish_needed(ITEM, BASE))

    async def test_publication_is_separate_and_scoped_to_address(self):
        store.save_gallery(ITEM, (photo("red"),))
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.transport)) as client:
            await publisher.publish_one(ITEM, BASE, TOKEN, client)
        store.save_gallery(ITEM, (photo("red"), photo("yellow")))
        self.assertIsNotNone(thumbs.thumbnail_url(ITEM))
        self.assertTrue(publisher.publish_needed(ITEM, "https://other.example.org/p"))
        store.defer(ITEM)
        self.assertIsNotNone(thumbs.thumbnail_url(ITEM))
        self.assertFalse(publisher.publish_needed(ITEM, BASE))

    async def test_republish_after_week_and_retry_delay(self):
        store.save_gallery(ITEM, (photo("red"),))
        store.save_thumbnail_publication(ITEM, BASE, {
            "digest": store.image_digest(ITEM), "published_at": 1000,
        })
        self.assertFalse(publisher.publish_needed(ITEM, BASE, now=1001))
        self.assertTrue(publisher.publish_needed(ITEM, BASE, now=1000 + publisher.REPUBLISH_SECONDS))
        store.save_thumbnail_publication(ITEM, BASE, {"retry_at": 2000})
        self.assertFalse(publisher.publish_needed(ITEM, BASE, now=1999))
        self.assertTrue(publisher.publish_needed(ITEM, BASE, now=2000))
