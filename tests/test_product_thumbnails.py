"""Версия ссылки меняется вместе с оригиналом, секретов в ней нет."""
import io
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from uuid import UUID
from app.integrations import product_thumbnails as thumbs


class ThumbnailTests(unittest.TestCase):
    def test_local_or_unsafe_base_does_not_generate_url(self):
        for url in (None, 'http://example.org', 'https://localhost', 'https://127.0.0.1',
                    'https://user:pass@example.org', 'https://example.org?token=secret'):
            self.assertIsNone(thumbs.thumbnail_base(url))

    def test_versioned_preview_url_and_empty_fallback(self):
        item = str(UUID(int=1))
        with patch.object(thumbs, 'settings', SimpleNamespace(product_thumbnail_base_url='https://media.example.org/p/', product_thumbnail_mode='local')), \
                patch.object(thumbs, 'image_digest', side_effect=['a'*64, 'b'*64, None]):
            self.assertEqual(thumbs.thumbnail_url(item), f'https://media.example.org/p/{item}/{"a"*64}.jpg')
            self.assertEqual(thumbs.thumbnail_url(item), f'https://media.example.org/p/{item}/{"b"*64}.jpg')
            self.assertIsNone(thumbs.thumbnail_url(item))

    def test_real_thumbnail_is_small_jpeg(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Опциональный Pillow нужен при размещении сервиса миниатюр')
        from run_product_thumbnail_server import resize_thumbnail
        raw = io.BytesIO()
        Image.new('RGBA', (1200, 800), (255, 0, 0, 100)).save(raw, format='PNG')
        with Image.open(io.BytesIO(resize_thumbnail(raw.getvalue()))) as preview:
            self.assertEqual(preview.format, 'JPEG')
            self.assertEqual(preview.size, (160, 107))


class ThumbnailRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_digest_is_served(self):
        import hashlib
        from aiohttp import web
        from aiohttp.test_utils import make_mocked_request
        from app.integrations.moysklad.product_images import ProductImage
        import run_product_thumbnail_server as server
        item = str(UUID(int=2))
        image = ProductImage(b'current-image', 'product.jpg')
        digest = hashlib.sha256(image.content).hexdigest()
        router = server.build_app().router
        # Invoke the actual registered handler without binding a network socket.
        handler = next(route.handler for route in router.routes() if route.method == 'GET')
        with patch.object(server, 'image_digest', return_value=digest), \
                patch.object(server, 'read_image', return_value=image) as read, \
                patch.object(server, 'resize_thumbnail', return_value=b'jpeg-preview'):
            old = make_mocked_request('GET', '/', match_info={'item_id': item, 'digest': 'a'*64})
            with self.assertRaises(web.HTTPNotFound):
                await handler(old)
            read.assert_not_called()
            current = make_mocked_request('GET', '/', match_info={'item_id': item, 'digest': digest})
            response = await handler(current)
            self.assertEqual(response.body, b'jpeg-preview')
            self.assertEqual(response.content_type, 'image/jpeg')
