"""HTTP-контракт фото: только GET, редиректы без токена, кеш и безопасный отказ."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx

from app.integrations.moysklad import product_images as images

ITEM_ID = str(UUID(int=1001))
DOWNLOAD = f"https://api.moysklad.ru/api/remap/1.2/download/{UUID(int=1002)}"
PNG = b"\x89PNG\r\n\x1a\nimage-test"
JPEG = b"\xff\xd8\xffimage-test"


class ProductImagesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        images._cache.clear()
        self.addCleanup(images._cache.clear)
        self.settings = SimpleNamespace(moysklad_token="unit-token-only")
        p = patch.object(images, "settings", self.settings)
        p.start()
        self.addCleanup(p.stop)

    def http(self, handler):
        constructor = httpx.AsyncClient
        return patch.object(images.httpx, "AsyncClient", side_effect=lambda **kwargs: constructor(
            **kwargs, transport=httpx.MockTransport(handler),
        ))

    def payload(self, rows=None):
        return {"rows": rows if rows is not None else [
            {"miniature": {"href": DOWNLOAD + "?miniature=true"},
             "meta": {"downloadHref": DOWNLOAD}},
        ]}

    def assortment(self, *, kind="product", size=1):
        return {"rows": [{"id": ITEM_ID, "images": {"meta": {
            "href": f"https://api.moysklad.ru/api/remap/1.2/entity/{kind}/{ITEM_ID}/images", "size": size,
        }}}]}

    async def test_first_image_is_loaded_by_exact_uuid_and_cached(self):
        requests = []

        def handle(request):
            requests.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "Bearer unit-token-only")
            if request.url.path.endswith("assortment"):
                self.assertEqual(request.url.params["filter"], f"id={ITEM_ID};archived=true;archived=false")
                self.assertNotIn("expand", request.url.params)
                self.assertEqual(request.url.params["limit"], "1")
                return httpx.Response(200, json=self.assortment())
            if request.url.path.endswith("images"):
                return httpx.Response(200, json=self.payload())
            self.assertEqual(str(request.url), DOWNLOAD)
            return httpx.Response(200, content=PNG)

        with self.http(handle):
            first = await images.get_product_image(ITEM_ID)
            second = await images.get_product_image(ITEM_ID)
        self.assertEqual(first, images.ProductImage(PNG, "product.png"))
        self.assertIs(second, first)
        self.assertEqual(len(requests), 3)

    async def test_original_and_storage_redirect_do_not_leak_token(self):
        seen = []

        def handle(request):
            seen.append(request)
            if request.url.path.endswith("assortment"):
                return httpx.Response(200, json=self.assortment())
            if request.url.path.endswith("images"):
                return httpx.Response(200, json=self.payload([{"meta": {"downloadHref": DOWNLOAD}}]))
            if request.url.host == "api.moysklad.ru":
                return httpx.Response(302, headers={"location": "https://storage.example/photo?signature=private"})
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(200, content=JPEG)

        with self.http(handle):
            image = await images.get_product_image(ITEM_ID)
        self.assertEqual(image.filename, "product.jpg")
        self.assertEqual(len(seen), 4)

    async def test_background_sync_fetches_all_originals_not_miniatures(self):
        second = f"https://api.moysklad.ru/api/remap/1.2/download/{UUID(int=1004)}"
        seen = []

        def handle(request):
            seen.append(str(request.url))
            if request.url.path.endswith("assortment"):
                return httpx.Response(200, json=self.assortment(size=2))
            if request.url.path.endswith("images"):
                return httpx.Response(200, json={"meta": {"size": 2}, "rows": [
                    {"miniature": {"href": DOWNLOAD + "?miniature=true"},
                     "meta": {"downloadHref": DOWNLOAD}},
                    {"miniature": {"href": second + "?miniature=true"},
                     "meta": {"downloadHref": second}},
                ]})
            return httpx.Response(200, content=PNG if str(request.url) == DOWNLOAD else JPEG)

        with self.http(handle):
            gallery = await images.fetch_product_images_strict(ITEM_ID)
        self.assertEqual(gallery, (images.ProductImage(PNG, "product.png"),
                                   images.ProductImage(JPEG, "product.jpg")))
        self.assertIn(DOWNLOAD, seen)
        self.assertIn(second, seen)
        self.assertFalse(any("miniature=true" in url for url in seen))

    async def test_background_sync_retries_and_reports_safe_request_stage(self):
        attempts = 0

        async def fail(item_id, token, progress):
            nonlocal attempts
            attempts += 1
            progress.start_request(
                "https://api.moysklad.ru/api/remap/1.2/entity/assortment?secret=hidden",
                "assortment",
            )
            raise httpx.ConnectTimeout("private-url-must-not-be-printed")

        with patch.object(images, "_fetch_gallery", side_effect=fail), \
                patch.object(images.asyncio, "sleep", AsyncMock()) as sleep:
            with self.assertRaises(images.ImageSyncFetchError) as caught:
                await images.fetch_product_images_strict(ITEM_ID)
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.await_count, 2)
        error = caught.exception
        self.assertEqual((error.kind, error.stage, error.host, error.attempts),
                         ("ConnectTimeout", "assortment", "api.moysklad.ru", 3))
        self.assertNotIn("hidden", repr(error))

    async def test_api_download_rejects_image_accept_header(self):
        def handle(request):
            # Контракт API из документации: старый клиент получает 400/1062.
            if request.headers.get("accept") != "application/json;charset=utf-8":
                return httpx.Response(400, json={"errors": [{"code": 1062}]})
            self.assertEqual(request.headers["accept-encoding"], "gzip")
            if request.url.path.endswith("assortment"):
                return httpx.Response(200, json=self.assortment())
            if request.url.path.endswith("images"):
                return httpx.Response(200, json=self.payload())
            return httpx.Response(200, content=PNG)

        with self.http(handle):
            self.assertEqual(await images.get_product_image(ITEM_ID),
                             images.ProductImage(PNG, "product.png"))

    async def test_no_photo_is_cached_briefly_then_rechecked(self):
        with patch.object(images.time, "monotonic", return_value=100) as clock, \
                patch.object(images, "_fetch", AsyncMock(return_value=None)) as fetch:
            self.assertIsNone(await images.get_product_image(ITEM_ID))
            self.assertIsNone(await images.get_product_image(ITEM_ID))
            fetch.assert_awaited_once()
            clock.return_value += images.EMPTY_TTL + 1
            await images.get_product_image(ITEM_ID)
            self.assertEqual(fetch.await_count, 2)

    async def test_photo_refreshes_after_ttl_and_token_change(self):
        photo = images.ProductImage(PNG, "product.png")
        with patch.object(images.time, "monotonic", return_value=100) as clock, \
                patch.object(images, "_fetch", AsyncMock(return_value=photo)) as fetch:
            await images.get_product_image(ITEM_ID)
            clock.return_value += images.IMAGE_TTL + 1
            await images.get_product_image(ITEM_ID)
            self.settings.moysklad_token = "another-unit-account"
            await images.get_product_image(ITEM_ID)
            self.assertEqual(fetch.await_count, 3)

    async def test_missing_token_and_invalid_uuid_never_make_http_request(self):
        with patch.object(images, "_fetch", AsyncMock()) as fetch:
            self.settings.moysklad_token = ""
            self.assertIsNone(await images.get_product_image(ITEM_ID))
            with self.assertRaises(ValueError):
                await images.get_product_image("not-a-uuid")
        fetch.assert_not_awaited()

    async def test_http_errors_and_timeout_keep_text_fallback_and_hide_secrets(self):
        request = httpx.Request("GET", "https://storage.example/?secret=do-not-log")
        error = httpx.HTTPStatusError("do-not-log", request=request,
                                     response=httpx.Response(403, request=request))
        for failure in (error, httpx.ConnectError("do-not-log"), TimeoutError("do-not-log")):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(images, "_fetch", AsyncMock(side_effect=failure)) as fetch, \
                    self.assertLogs(images.logger, "WARNING") as log:
                images._cache.clear()
                self.assertIsNone(await images.get_product_image(ITEM_ID))
                self.assertIsNone(await images.get_product_image(ITEM_ID))
                fetch.assert_awaited_once()
                self.assertNotIn("do-not-log", " ".join(log.output))
                self.assertNotIn("unit-token-only", " ".join(log.output))

    async def test_total_time_budget_cancels_slow_download(self):
        import asyncio

        async def slow(*args):
            await asyncio.Event().wait()

        with patch.object(images, "_fetch", slow), patch.object(images, "LOAD_TIMEOUT", .01), \
                self.assertLogs(images.logger, "WARNING"):
            self.assertIsNone(await images.get_product_image(ITEM_ID))

    async def test_connect_timeout_logs_stage_and_host_before_any_response(self):
        for stage, host in (("assortment", "api.moysklad.ru"), ("images", "api.moysklad.ru"),
                            ("download_api", "api.moysklad.ru"), ("download_storage", "storage.example")):
            images._cache.clear()

            def handle(request):
                current = ("assortment" if request.url.path.endswith("assortment") else
                           "images" if request.url.path.endswith("images") else
                           "download_api" if request.url.host == "api.moysklad.ru" else "download_storage")
                if current == stage:
                    raise httpx.ConnectTimeout("private-do-not-log", request=request)
                if current == "assortment":
                    return httpx.Response(200, json=self.assortment())
                if current == "images":
                    return httpx.Response(200, json=self.payload())
                return httpx.Response(302, headers={"location": "https://storage.example/photo?private-do-not-log"})

            with self.subTest(stage=stage), self.http(handle), self.assertLogs(images.logger, "WARNING") as log:
                self.assertIsNone(await images.get_product_image(ITEM_ID))
            output = " ".join(log.output)
            self.assertIn("ошибка=ConnectTimeout", output)
            self.assertIn(f"этап={stage}", output)
            self.assertIn(f"сервер={host}", output)
            self.assertNotIn("private-do-not-log", output)
            self.assertNotIn("unit-token-only", output)

    async def test_total_budget_keeps_last_storage_stage_when_download_stalls(self):
        import asyncio

        async def handle(request):
            if request.url.path.endswith("assortment"):
                return httpx.Response(200, json=self.assortment())
            if request.url.path.endswith("images"):
                return httpx.Response(200, json=self.payload())
            if request.url.host == "api.moysklad.ru":
                return httpx.Response(302, headers={"location": "https://storage.example/photo?private-do-not-log"})
            await asyncio.Event().wait()

        with self.http(handle), patch.object(images, "LOAD_TIMEOUT", .02), \
                self.assertLogs(images.logger, "WARNING") as log:
            self.assertIsNone(await images.get_product_image(ITEM_ID))
        output = " ".join(log.output)
        self.assertIn("ошибка=TimeoutError", output)
        self.assertIn("этап=download_storage", output)
        self.assertIn("сервер=storage.example", output)
        self.assertNotIn("private-do-not-log", output)

    async def test_parallel_card_requests_keep_separate_failure_contexts(self):
        import asyncio

        other_id = str(UUID(int=1003))

        async def fetch(item_id, token, progress):
            if item_id == ITEM_ID:
                progress.start_request("https://api.moysklad.ru/api/remap/1.2/entity/assortment", "assortment")
            else:
                progress.start_request("https://storage.example/photo?private-do-not-log", "download_storage")
            await asyncio.sleep(0)
            raise httpx.ConnectTimeout("private-do-not-log")

        with patch.object(images, "_fetch", fetch), self.assertLogs(images.logger, "WARNING") as log:
            self.assertEqual(await asyncio.gather(images.get_product_image(ITEM_ID),
                                                  images.get_product_image(other_id)), [None, None])
        for item_id, stage, host in ((ITEM_ID, "assortment", "api.moysklad.ru"),
                                     (other_id, "download_storage", "storage.example")):
            output = next(line for line in log.output if f"товар={item_id}" in line)
            self.assertIn(f"этап={stage}", output)
            self.assertIn(f"сервер={host}", output)
            self.assertNotIn("private-do-not-log", output)

    async def test_bad_responses_never_become_photos(self):
        cases = [
            (self.assortment(), self.payload(), b"<html>error</html>", {}),
            (self.assortment(), self.payload(), PNG, {"content-length": str(images.MAX_IMAGE_BYTES + 1)}),
            ({"rows": [{"id": str(UUID(int=999))}]}, self.payload(), PNG, {}),
            ({"rows": "invalid"}, self.payload(), PNG, {}),
            (self.assortment(), {"rows": "invalid"}, PNG, {}),
            (self.assortment(), self.payload([{"meta": {"downloadHref": "https://evil.example/picture"}}]), PNG, {}),
            (self.assortment(), self.payload(), PNG, {"location": "http://storage.example/insecure"}),
        ]
        for assortment, payload, content, headers in cases:
            images._cache.clear()

            def handle(request):
                if request.url.path.endswith("assortment"):
                    return httpx.Response(200, json=assortment)
                if request.url.path.endswith("images"):
                    return httpx.Response(200, json=payload)
                return httpx.Response(302 if "location" in headers else 200, content=content, headers=headers)

            with self.subTest(payload=payload, headers=headers), self.http(handle), \
                    self.assertLogs(images.logger, "WARNING"):
                self.assertIsNone(await images.get_product_image(ITEM_ID))

    async def test_stream_limit_also_applies_without_content_length(self):
        with patch.object(images, "MAX_IMAGE_BYTES", 10):
            def handle(request):
                if request.url.path.endswith("assortment"):
                    return httpx.Response(200, json=self.assortment())
                if request.url.path.endswith("images"):
                    return httpx.Response(200, json=self.payload())
                return httpx.Response(200, content=PNG, headers={"content-length": "0"})

            with self.http(handle), self.assertLogs(images.logger, "WARNING"):
                self.assertIsNone(await images.get_product_image(ITEM_ID))

    async def test_metadata_only_assortment_uses_documented_image_collection(self):
        for kind in ("product", "variant", "bundle"):
            images._cache.clear()
            requests = []

            def handle(request):
                requests.append(request)
                if request.url.path.endswith("assortment"):
                    if "expand" in request.url.params:
                        return httpx.Response(400, json={"errors": [{"code": 1089}]})
                    return httpx.Response(200, json=self.assortment(kind=kind))
                if request.url.path.endswith("images"):
                    self.assertEqual(request.url.path, f"/api/remap/1.2/entity/{kind}/{ITEM_ID}/images")
                    return httpx.Response(200, json=self.payload())
                return httpx.Response(200, content=PNG)

            with self.subTest(kind=kind), self.http(handle):
                self.assertIsNotNone(await images.get_product_image(ITEM_ID))
            self.assertEqual(len(requests), 3)

    async def test_missing_image_metadata_or_empty_collection_stops_before_download(self):
        for assortment, expected_requests in (({"rows": []}, 1),
                                               (self.assortment(size=0), 1),
                                               (self.assortment(), 2)):
            images._cache.clear()
            requests = []

            def handle(request):
                requests.append(request)
                if request.url.path.endswith("assortment"):
                    return httpx.Response(200, json=assortment)
                self.assertTrue(request.url.path.endswith("images"))
                return httpx.Response(200, json={"rows": []})

            with self.subTest(assortment=assortment), self.http(handle):
                self.assertIsNone(await images.get_product_image(ITEM_ID))
            self.assertEqual(len(requests), expected_requests)

    async def test_http_400_log_identifies_stage_and_api_code_without_response_text(self):
        for suffix, stage, code in (("assortment", "assortment", 1089),
                                    ("images", "images", 1040),
                                    (str(UUID(int=1002)), "download_api", 1062)):
            images._cache.clear()

            def handle(request):
                if request.url.path.endswith(suffix):
                    return httpx.Response(400, json={"errors": [{"code": code, "error": "private-do-not-log"}]})
                if request.url.path.endswith("assortment"):
                    return httpx.Response(200, json=self.assortment())
                if request.url.path.endswith("images"):
                    return httpx.Response(200, json=self.payload())
                self.fail("Неожиданный запрос")

            with self.subTest(stage=stage), self.http(handle), self.assertLogs(images.logger, "WARNING") as log:
                self.assertIsNone(await images.get_product_image(ITEM_ID))
            rendered = " ".join(log.output)
            self.assertIn(f"этап={stage}", rendered)
            self.assertIn(f"код_МС={code}", rendered)
            self.assertNotIn("private-do-not-log", rendered)
            self.assertNotIn("unit-token-only", rendered)

    def test_cache_is_bounded_by_memory_and_item_count(self):
        photo = images.ProductImage(b"1234", "product.png")
        with patch.object(images, "MAX_CACHE_BYTES", 8), patch.object(images, "MAX_CACHE_ITEMS", 3):
            for index in range(4):
                images._cache_result(("account", str(index)), photo, 100)
            self.assertEqual(len(images._cache), 2)
            for index in range(4, 10):
                images._cache_result(("account", str(index)), None, 100)
            self.assertEqual(len(images._cache), 3)
