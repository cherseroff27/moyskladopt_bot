"""Оригиналы и Telegram file_id переживают перезапуск, не смешивая ботов."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from app.integrations import product_image_store as store
from app.integrations.moysklad.product_images import ProductImage

ITEM = str(UUID(int=7))
PNG = ProductImage(b"\x89PNG\r\n\x1a\nfirst", "product.png")
JPG = ProductImage(b"\xff\xd8\xffsecond", "product.jpg")


class ImageStoreTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        settings = SimpleNamespace(moysklad_token="test-account", bot_token="123:secret")
        for name, value in (("ROOT", Path(folder.name)), ("settings", settings)):
            guard = patch.object(store, name, value)
            guard.start()
            self.addCleanup(guard.stop)
        self.settings = settings

    def test_gallery_and_file_id_are_persistent_and_scoped(self):
        self.assertTrue(store.due(ITEM))
        store.save_gallery(ITEM, (PNG, JPG))
        self.assertEqual(store.read_gallery(ITEM), (PNG, JPG))
        self.assertEqual(store.gallery_count(ITEM), 2)
        self.assertFalse(store.due(ITEM))
        store.remember_photo_id(ITEM, "photo-id")
        self.assertEqual(store.photo_id(ITEM), "photo-id")
        self.settings.bot_token = "456:another"
        self.assertIsNone(store.photo_id(ITEM))
        self.settings.bot_token = "123:secret"
        store.save_gallery(ITEM, (PNG, JPG))
        self.assertEqual(store.photo_id(ITEM), "photo-id")
        store.save_gallery(ITEM, (JPG,))
        self.assertIsNone(store.photo_id(ITEM))
        self.assertEqual(store.read_gallery(ITEM), (JPG,))
        self.settings.moysklad_token = "another-account"
        self.assertIsNone(store.read_image(ITEM))

    def test_card_image_does_not_mark_gallery_complete(self):
        store.save_image(ITEM, PNG)
        self.assertTrue(store.due(ITEM))
        self.assertEqual(store.read_image(ITEM), PNG)
        store.defer(ITEM)
        self.assertFalse(store.due(ITEM))

    def test_removed_photo_is_known_empty_and_invalidates_preview(self):
        store.save_gallery(ITEM, (PNG,))
        previous = store.image_digest(ITEM)
        store.remember_photo_id(ITEM, "old-photo")
        self.assertIsNotNone(previous)
        store.save_gallery(ITEM, (JPG,))
        self.assertNotEqual(store.image_digest(ITEM), previous)
        self.assertIsNone(store.photo_id(ITEM))
        self.assertEqual(store.read_image(ITEM), JPG)
        store.save_gallery(ITEM, ())
        self.assertTrue(store.known_empty(ITEM))
        self.assertIsNone(store.image_digest(ITEM))
        self.assertIsNone(store.read_image(ITEM))

    def test_download_failure_preserves_successful_gallery_and_defers_retry(self):
        store.save_gallery(ITEM, (PNG, JPG))
        checked = store.refresh_priority(ITEM)
        store.defer(ITEM, seconds=100)
        self.assertEqual(store.refresh_priority(ITEM), checked)
        self.assertEqual(store.read_gallery(ITEM), (PNG, JPG))
        self.assertFalse(store.due(ITEM))
        unknown = str(UUID(int=8))
        store.defer(unknown, seconds=100)
        self.assertFalse(store.known_empty(unknown))
        self.assertFalse(store.due(unknown))
