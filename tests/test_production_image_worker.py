"""D6.2: local volumes and synthetic HTTP only, never real services."""
from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image

from app import production_image_worker as worker
from app import production_image_check as source
from app.services.production_image_cache import Cache, CacheError, QuotaError, filename, writer_lock
from app.production_moysklad import API, ROOT

ITEM = "00000000-0000-4000-8000-000000000001"
SECOND = "00000000-0000-4000-8000-000000000002"
THIRD = "00000000-0000-4000-8000-000000000003"
URL = f"{API}{ROOT}/download/{SECOND}"
URL2 = f"{API}{ROOT}/download/{THIRD}"
TOKEN = "fixture-only-ms-token-not-real"
SECRET = "fixture_only_upload_key_not_real_123456789"
ENV = {"ECZ_PRODUCTION_MODE": "runtime", worker.MODE: "images-only"}
LIVE = {**ENV, worker.ACTIVATION: worker.PERMIT, "MOYSKLAD_TOKEN": TOKEN, worker.UPLOAD: SECRET}
BASE = Path(__file__).resolve().parents[1]
NOW = 1_798_000_000


def picture(color="red", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (240, 150), color).save(buf, fmt)
    return buf.getvalue()


class Guards(unittest.TestCase):
    def test_check_and_rehearse_require_empty_secrets(self):
        for action in ("check", "rehearse"):
            self.assertEqual(worker.validate_environment(action, environ=ENV)[:2], (None, None))
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, environ=LIVE)

    def test_activation_and_confirmation_required(self):
        for action in ("once", "loop"):
            self.assertEqual(worker.validate_environment(action, worker.PERMIT, environ=LIVE)[:2], (TOKEN, SECRET))
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, environ=LIVE)
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, worker.PERMIT, environ={**LIVE, worker.ACTIVATION: "disabled"})

    def test_separate_upload_secret(self):
        for secret in ("", "short", TOKEN, "invalid secret" * 4):
            with self.subTest(secret=secret), self.assertRaises(worker.WorkerError):
                worker.validate_environment("once", worker.PERMIT, environ={**LIVE, worker.UPLOAD: secret})

    def test_forbidden_secrets(self):
        for key in source.FORBIDDEN:
            with self.subTest(key=key), self.assertRaises(worker.WorkerError):
                worker.validate_environment("check", environ={**ENV, key: SECRET})

    def test_bounds_and_query(self):
        for kwargs in ({"limit": 0}, {"limit": 101}, {"interval": 1}, {"interval": 61}, {"query": "abc"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(worker.WorkerError):
                worker.validate_environment("check", environ=ENV, **kwargs)
        for quota in ("0", "99999", "abc", "-1"):
            with self.subTest(quota=quota), self.assertRaises(worker.WorkerError):
                worker.validate_environment("check", environ={**ENV, "ECZ_IMAGE_CACHE_MIB": quota})
        worker.validate_environment("once", worker.PERMIT, query="Победа", environ=LIVE)

    def test_requires_runtime_mode(self):
        with self.assertRaises(worker.WorkerError):
            worker.validate_environment("check", environ={})

    def test_safe_error_never_echoes_arbitrary_exception(self):
        self.assertEqual(worker.safe_error(ValueError(TOKEN)), "ValueError")

    def test_compose_volume_and_isolation(self):
        s = (BASE / "deploy/production/compose.image-worker.yml").read_text()
        for value in ('image_cache:/var/lib/ecz-images', 'read_only: true', 'BOT_TOKEN: ""',
                      'PRODUCT_THUMBNAIL_UPLOAD_TOKEN: ""', 'restart: unless-stopped', 'stop_grace_period: 160s'):
            self.assertIn(value, s)
        self.assertNotIn("ports:", s)
        d = (BASE / "deploy/production/Dockerfile.app").read_text()
        self.assertIn("install -d -m 0750 -o 10001 -g 10001 /var/lib/ecz-images", d)
        self.assertIn("USER 10001:10001", d)

    def test_volume_marker(self):
        from app.services.production_image_cache import MARKER, MARKER_VALUE
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(worker.WorkerError):
                worker.verify_volume(root)
            (root / MARKER).write_text(MARKER_VALUE, encoding="ascii", newline="\n")
            worker.verify_volume(root)


class EnvCreator(unittest.TestCase):
    def load(self):
        spec = importlib.util.spec_from_file_location("d6env", BASE / "deploy/production/create-image-env.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_selects_existing_store_key_only(self):
        m = self.load()
        value = m.token_from_inspect(json.dumps(["OTHER=do-not-copy", "ECZ_UPLOAD_TOKEN=" + SECRET]))
        self.assertEqual(value, SECRET)
        for bad in ([], ["ECZ_UPLOAD_TOKEN=x"], ["ECZ_UPLOAD_TOKEN="+SECRET]*2):
            with self.assertRaises(ValueError):
                m.token_from_inspect(json.dumps(bad))

    def test_create_once_and_not_activated(self):
        m = self.load()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / m.FILENAME
            m.write_env(path, SECRET)
            text = path.read_text()
            self.assertIn("ECZ_IMAGE_UPLOAD_TOKEN=" + SECRET, text)
            self.assertIn("s3.ru-6.storage.selcloud.ru", text)
            self.assertNotIn("ACTIVATION", text)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                m.write_env(path, SECRET)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = Cache(self.root, 2 * 1024**2, disk_reserve=0)
        self.a, self.b = picture("red"), picture("blue")

    def test_persistent_full_gallery(self):
        self.assertTrue(self.cache.commit_gallery(ITEM, (self.a, self.b), NOW))
        new = Cache(self.root, 2*1024**2, disk_reserve=0)
        state = new.state(ITEM)
        self.assertEqual([new.read_blob(ITEM, r) for r in state["gallery"]], [self.a, self.b])
        self.assertEqual(state["checked_at"], NOW)

    def test_webp_mixed_gallery_preserves_originals_and_old_manifests(self):
        webp = picture("green", "WEBP")
        jpeg = picture("red", "JPEG")
        self.cache.commit_gallery(ITEM, (self.a, jpeg), NOW)
        old = self.cache.state(ITEM)
        self.cache.commit_gallery(SECOND, (webp, self.a, jpeg), NOW)
        new = Cache(self.root, 2 * 1024**2, disk_reserve=0)
        new.recover()
        self.assertEqual(new.state(ITEM), old)
        self.assertEqual([new.read_blob(ITEM, r) for r in old["gallery"]], [self.a, jpeg])
        gallery = new.state(SECOND)["gallery"]
        self.assertEqual([r["ext"] for r in gallery], ["webp", "png", "jpg"])
        self.assertEqual([new.read_blob(SECOND, r) for r in gallery], [webp, self.a, jpeg])
        self.assertEqual(gallery[0]["sha256"], hashlib.sha256(webp).hexdigest())

    def test_webp_recovery_only_removes_unreferenced_blobs(self):
        webp = picture("green", "WEBP")
        self.cache.commit_gallery(ITEM, (webp,), NOW)
        directory = self.cache.directory(ITEM)
        orphan = directory / ("0" * 64 + ".webp")
        orphan.write_bytes(b"orphan")
        new = Cache(self.root, 2 * 1024**2, disk_reserve=0)
        new.recover()
        self.assertFalse(orphan.exists())
        self.assertEqual(new.read_blob(ITEM, new.state(ITEM)["gallery"][0]), webp)
        new.commit_gallery(ITEM, (self.a,), NOW + 1)
        self.assertFalse(list(directory.glob("*.webp")))

    def test_identical_refresh_reuses_blobs(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        path = self.cache.directory(ITEM) / filename(self.cache.state(ITEM)["gallery"][0])
        stamp = path.stat().st_mtime_ns
        self.assertFalse(self.cache.commit_gallery(ITEM, (self.a,), NOW+1))
        self.assertEqual(path.stat().st_mtime_ns, stamp)

    def test_confirmed_empty_differs_from_unknown(self):
        self.assertIsNone(self.cache.state(ITEM)["gallery"])
        self.cache.commit_gallery(ITEM, (), NOW)
        self.assertEqual(self.cache.state(ITEM)["gallery"], [])
        self.assertEqual(self.cache.state(ITEM)["checked_at"], NOW)

    def test_atomic_replacement_and_cleanup(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        old = self.cache.state(ITEM)["gallery"][0]
        self.cache.commit_gallery(ITEM, (self.b,), NOW+1)
        self.assertFalse((self.cache.directory(ITEM)/filename(old)).exists())
        self.assertEqual(self.cache.bytes, self.cache.measure())

    def test_manifest_failure_preserves_previous_gallery(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        old = self.cache.state(ITEM)
        with patch.object(self.cache, "save_state", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                self.cache.commit_gallery(ITEM, (self.b,), NOW+1)
        self.assertEqual(self.cache.state(ITEM), old)
        self.assertEqual(self.cache.read_blob(ITEM, old["gallery"][0]), self.a)
        self.assertEqual(len(list(self.cache.directory(ITEM).glob("*.png"))), 1)

    def test_quota_refusal_keeps_previous(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        old = self.cache.state(ITEM)
        self.cache.max_bytes = self.cache.bytes
        with self.assertRaises(QuotaError):
            self.cache.commit_gallery(ITEM, (self.b,), NOW+1)
        self.assertEqual(self.cache.state(ITEM), old)

    def test_disk_reserve_refusal(self):
        self.cache.disk_reserve = 10**18
        with self.assertRaises(QuotaError):
            self.cache.commit_gallery(ITEM, (self.a,), NOW)

    def test_recover_orphan_not_referenced(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        path = self.cache.directory(ITEM)/("0"*64+".png")
        path.write_bytes(b"orphan")
        unknown = self.cache.directory(ITEM)/"keep.txt"
        unknown.write_text("untouched")
        restored = Cache(self.root, 2*1024**2, disk_reserve=0)
        restored.recover()
        self.assertFalse(path.exists())
        self.assertTrue(unknown.exists())
        self.assertEqual(restored.read_blob(ITEM, restored.state(ITEM)["gallery"][0]), self.a)

    def test_corrupt_manifest_never_deletes_blobs(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        path = self.cache.directory(ITEM)/"manifest.json"
        path.write_text("{bad")
        with self.assertRaises(CacheError):
            self.cache.recover()
        self.assertEqual(len(list(self.cache.directory(ITEM).glob("*.png"))), 1)

    def test_digest_corruption_detected(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        row = self.cache.state(ITEM)["gallery"][0]
        (self.cache.directory(ITEM)/filename(row)).write_bytes(b"x"*row["size"])
        with self.assertRaises(CacheError):
            self.cache.read_blob(ITEM, row)

    def test_missing_blob_schedules_repair_even_when_fresh(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        row = self.cache.state(ITEM)["gallery"][0]
        (self.cache.directory(ITEM)/filename(row)).unlink()
        self.assertEqual(worker.select_items(self.cache, (ITEM,), 1, NOW+1), (ITEM,))

    def test_retry_blocks_and_progress_resumes(self):
        self.cache.commit_gallery(ITEM, (self.a,), NOW)
        state = self.cache.state(ITEM)
        self.cache.save_state(ITEM, {**state, "published_digest": state["gallery"][0]["sha256"], "published_at": NOW})
        restored = Cache(self.root, 2*1024**2, disk_reserve=0)
        self.assertEqual(worker.select_items(restored, (ITEM, SECOND), 1, NOW+1), (SECOND,))
        restored.save_state(SECOND, {**restored.state(SECOND), "retry_at": NOW+worker.RETRY})
        self.assertFalse(worker.select_items(restored, (ITEM, SECOND), 2, NOW+1))

    @unittest.skipUnless(os.name == "posix", "flock runs inside the Linux production container")
    def test_single_writer_lock(self):
        with writer_lock(self.root):
            with self.assertRaises(CacheError):
                with writer_lock(self.root):
                    self.fail("second lock acquired")


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    async def links(self, stated=2, size=2, urls=(URL, URL2), wrong=False):
        def handle(r):
            if r.url.path.endswith("assortment"):
                return httpx.Response(200, json={"rows": [{"id": SECOND if wrong else ITEM,
                    "images": {"meta": {"href": f"{API}{ROOT}/entity/product/{ITEM}/images", "size": stated}}}]})
            self.assertEqual(r.url.params["limit"], "20")
            return httpx.Response(200, json={"meta": {"size": size},
                "rows": [{"meta": {"downloadHref": url}} for url in urls]})
        async with httpx.AsyncClient(base_url=API, transport=httpx.MockTransport(handle)) as api:
            return await worker.gallery_links(api, ITEM)

    async def test_complete_ordered_gallery(self):
        self.assertEqual(await self.links(), (URL, URL2))

    async def test_confirmed_empty(self):
        self.assertEqual(await self.links(0, 0, ()), ())

    async def test_incomplete_or_changed_refused(self):
        for args in ((2, 2, (URL,)), (1, 2, (URL, URL2)), (21, 21, ())):
            with self.subTest(args=args), self.assertRaises(worker.WorkerError):
                await self.links(*args)

    async def test_wrong_item_refused(self):
        with self.assertRaises(worker.WorkerError):
            await self.links(wrong=True)

    async def test_duplicate_links_refused(self):
        with self.assertRaises(worker.WorkerError):
            await self.links(urls=(URL, URL))

    async def test_full_fetch_validates_every_image_and_checks_list_again(self):
        with patch.object(worker, "gallery_links", new=AsyncMock(return_value=(URL, URL2))) as links, \
             patch.object(source, "download_image", new=AsyncMock(side_effect=(picture("red"), picture("blue")))), \
             patch.object(worker.asyncio, "sleep", new=AsyncMock()):
            out = await worker.fetch_gallery(None, None, ITEM, TOKEN, set())
        self.assertEqual(len(out), 2)
        self.assertEqual(links.await_count, 2)

    async def test_webp_gallery_fetch_preserves_all_original_bytes(self):
        originals = (picture("red", "WEBP"), picture("blue", "WEBP"))
        with patch.object(worker, "gallery_links", new=AsyncMock(return_value=(URL, URL2))) as links, \
             patch.object(source, "download_image", new=AsyncMock(side_effect=originals)), \
             patch.object(worker.asyncio, "sleep", new=AsyncMock()):
            out = await worker.fetch_gallery(None, None, ITEM, TOKEN, set())
        self.assertEqual(out, originals)
        self.assertEqual(links.await_count, 2)

    async def test_invalid_second_image_refuses_entire_fetch(self):
        with patch.object(worker, "gallery_links", new=AsyncMock(return_value=(URL, URL2))), \
             patch.object(source, "download_image", new=AsyncMock(side_effect=(picture(), b"broken"))), \
             patch.object(worker.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(source.ImageCheckError):
                await worker.fetch_gallery(None, None, ITEM, TOKEN, set())

    async def test_changed_list_after_download_refuses(self):
        with patch.object(worker, "gallery_links", new=AsyncMock(side_effect=((URL,), (URL2,)))), \
             patch.object(source, "download_image", new=AsyncMock(return_value=picture())), \
             patch.object(worker.asyncio, "sleep", new=AsyncMock()):
            with self.assertRaises(worker.WorkerError):
                await worker.fetch_gallery(None, None, ITEM, TOKEN, set())


class PublishAndCycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Cache(self.tmp.name, 2*1024**2, disk_reserve=0)
        self.requests = []
        self.remote = {}
        self.now = time.time()

    def responder(self, request):
        self.requests.append(request)
        if request.method == "PUT":
            self.remote[str(request.url)] = request.content
            return httpx.Response(204, headers={"X-ECZ-Thumbnail-Store": "1"})
        if request.method == "GET":
            return httpx.Response(200, content=self.remote[str(request.url)])
        if request.method == "DELETE":
            return httpx.Response(204, headers={"X-ECZ-Thumbnail-Store": "1"})
        raise AssertionError("Unexpected method")

    async def publish(self, handler=None):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler or self.responder),
                                     follow_redirects=False) as client:
            return await worker.publish(self.cache, ITEM, client, SECRET)

    async def test_put_then_public_get_confirms_digest(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now)
        await self.publish()
        state = self.cache.state(ITEM)
        self.assertEqual(state["published_digest"], state["gallery"][0]["sha256"])
        self.assertEqual([r.method for r in self.requests], ["PUT", "GET"])
        self.assertEqual(self.requests[0].headers["Authorization"], f"Bearer {SECRET}")
        self.assertNotIn("Authorization", self.requests[1].headers)

    async def test_webp_retry_and_publish_jpeg_without_touching_old_gallery(self):
        self.cache.commit_gallery(SECOND, (picture(),), self.now)
        old = self.cache.state(SECOND)
        self.cache.save_state(ITEM, {**self.cache.state(ITEM), "retry_at": self.now-1})
        original = picture("green", "WEBP")
        fetch = AsyncMock(return_value=(original,))
        async def submit(item):
            self.assertEqual(item, ITEM)
            return await self.publish()
        result = await worker.cycle(self.cache, (ITEM,), 1, fetch, submit, asyncio.Event(),
                                    emit=lambda _: None, pause=0)
        self.assertTrue(result["complete"])
        state = self.cache.state(ITEM)
        self.assertEqual(state["retry_at"], 0)
        self.assertEqual(state["published_digest"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.cache.read_blob(ITEM, state["gallery"][0]), original)
        self.assertEqual(self.cache.state(SECOND), old)
        with Image.open(io.BytesIO(self.requests[0].content)) as thumb:
            thumb.load()
            self.assertEqual((thumb.format, thumb.size), ("JPEG", (160, 100)))
        self.assertTrue(str(self.requests[0].url).endswith(".jpg"))
        self.assertEqual([r.method for r in self.requests], ["PUT", "GET"])

    async def test_failed_publication_does_not_confirm(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now)
        with self.assertRaises(worker.WorkerError):
            await self.publish(lambda r: httpx.Response(204))
        self.assertIsNone(self.cache.state(ITEM)["published_digest"])

    async def test_bad_public_get_does_not_confirm(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now)
        def handle(r):
            return httpx.Response(200, content=b"wrong") if r.method == "GET" else self.responder(r)
        with self.assertRaises(worker.WorkerError):
            await self.publish(handle)
        self.assertIsNone(self.cache.state(ITEM)["published_digest"])

    async def test_no_remote_delete_for_unknown_or_untracked_empty(self):
        with self.assertRaises(worker.WorkerError):
            await self.publish()
        self.cache.commit_gallery(ITEM, (), self.now)
        self.assertFalse(await self.publish())
        self.assertFalse(self.requests)

    async def test_delete_only_previously_published_confirmed_empty(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now)
        await self.publish()
        self.cache.commit_gallery(ITEM, (), self.now+1)
        await self.publish()
        self.assertEqual(self.requests[-1].method, "DELETE")
        self.assertIsNone(self.cache.state(ITEM)["published_digest"])

    async def test_fetch_error_retains_original_and_published_digest(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now - worker.REFRESH-10)
        await self.publish()
        old = self.cache.state(ITEM)
        failed = AsyncMock(side_effect=worker.WorkerError("failure"))
        submit = AsyncMock()
        result = await worker.cycle(self.cache, (ITEM,), 1, failed, submit, asyncio.Event(), emit=lambda _: None, pause=0)
        self.assertEqual(result["fetch_errors"], 1)
        state = self.cache.state(ITEM)
        self.assertEqual(state["gallery"], old["gallery"])
        self.assertEqual(state["published_digest"], old["published_digest"])
        submit.assert_not_called()

    async def test_publication_retry_does_not_redownload_fresh_gallery(self):
        self.cache.commit_gallery(ITEM, (picture(),), self.now)
        self.cache.save_state(ITEM, {**self.cache.state(ITEM), "publish_retry_at": self.now-1})
        fetch = AsyncMock()
        submit = AsyncMock(return_value=True)
        result = await worker.cycle(self.cache, (ITEM,), 1, fetch, submit, asyncio.Event(), emit=lambda _: None, pause=0)
        self.assertEqual(result["published_this_cycle"], 1)
        fetch.assert_not_called()

    async def test_three_errors_bound_cycle(self):
        ids = tuple(f"00000000-0000-4000-8000-{i:012}" for i in range(1, 6))
        bad = AsyncMock(side_effect=worker.WorkerError("failure"))
        result = await worker.cycle(self.cache, ids, 5, bad, AsyncMock(), asyncio.Event(), emit=lambda _: None, pause=0)
        self.assertEqual(bad.await_count, 3)
        self.assertFalse(result["complete"])

    async def test_rehearse_leaves_no_files_in_real_root(self):
        await worker.rehearse(Path(self.tmp.name))
        self.assertEqual(list(Path(self.tmp.name).iterdir()), [])
