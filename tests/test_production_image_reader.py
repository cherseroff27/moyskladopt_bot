"""D6.3 reader tests use a D6.2 synthetic volume, no external services."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from app.services import production_image_reader as reader
from app.services.production_image_cache import Cache, MARKER, MARKER_VALUE, filename

ITEM = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000002"
NOW = 1_798_000_000


def picture(fmt="PNG", color="red"):
    stream = io.BytesIO()
    Image.new("RGB", (240, 150), color).save(stream, fmt)
    return stream.getvalue()


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / MARKER).write_text(MARKER_VALUE, encoding="ascii", newline="\n")
        self.cache = Cache(self.root, 8 * 1024**2, disk_reserve=0)

    def put(self, images, item=ITEM):
        self.cache.commit_gallery(item, images, NOW)
        return self.cache.state(item)["gallery"]

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def test_native_formats_and_order_no_writes(self):
        originals = [picture("WEBP"), picture("PNG"), picture("JPEG")]
        rows = self.put(originals)
        before = self.snapshot()
        self.assertEqual(reader.gallery_info(ITEM, root=self.root),
                         {"state": "ready", "photos": [r["sha256"] for r in rows]})
        for row, original, mime in zip(rows, originals, ("image/webp", "image/png", "image/jpeg")):
            photo = reader.read_original(ITEM, row["sha256"], root=self.root)
            self.assertEqual(photo.content, original)
            self.assertEqual(photo.content_type, mime)
        self.assertEqual(reader.read_original(ITEM, root=self.root).content, originals[0])
        self.assertEqual(self.snapshot(), before)

    def test_telegram_jpeg_and_gallery(self):
        self.put([picture("WEBP"), picture("PNG"), picture("JPEG")])
        before = self.snapshot()
        photos = reader.telegram_gallery(ITEM, root=self.root)
        self.assertEqual(len(photos), 3)
        for photo in photos:
            self.assertEqual(photo.filename, "product.jpg")
            with Image.open(io.BytesIO(photo.content)) as image:
                self.assertEqual(image.format, "JPEG")
                self.assertEqual(image.size, (240, 150))
        self.assertEqual(reader.telegram_photo(ITEM, root=self.root), photos[0])
        self.assertEqual(self.snapshot(), before)

    def test_pending_empty_and_missing_volume(self):
        self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "pending")
        self.put([])
        self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "empty")
        self.assertIsNone(reader.read_original(ITEM, root=self.root))
        (self.root / MARKER).unlink()
        self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "unavailable")
        self.assertIsNone(reader.published_thumbnail_url(ITEM, root=self.root))

    def test_digest_must_belong_to_product(self):
        self.put([picture()])
        other = self.put([picture(color="blue")], OTHER)[0]["sha256"]
        self.assertIsNone(reader.read_original(ITEM, other, root=self.root))
        self.assertIsNone(reader.read_original(ITEM, "../manifest.json", root=self.root))
        self.assertIsNone(reader.read_original("../", root=self.root))

    def test_hash_corruption_and_missing_file(self):
        rows = self.put([picture(), picture(color="blue")])
        blob = self.cache.directory(ITEM) / filename(rows[0])
        blob.write_bytes(b"x" * rows[0]["size"])
        self.assertIsNone(reader.read_original(ITEM, root=self.root))
        self.assertEqual(reader.telegram_gallery(ITEM, root=self.root), ())
        blob.unlink()
        self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "unavailable")

    def test_manifest_corruption(self):
        self.put([picture()])
        manifest = self.cache.directory(ITEM) / "manifest.json"
        for value in (b"{}", b"?" * 70000, b"{"):
            manifest.write_bytes(value)
            self.assertIsNone(reader.read_original(ITEM, root=self.root))
            self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "unavailable")

    def test_publication_matches_first_image(self):
        row = self.put([picture()])[0]
        self.assertIsNone(reader.published_thumbnail_url(ITEM, root=self.root))
        self.cache.save_state(ITEM, {**self.cache.state(ITEM), "published_digest": row["sha256"]})
        self.assertEqual(reader.published_thumbnail_url(ITEM, root=self.root),
                         f"{reader.THUMBNAIL_BASE}/{ITEM}/{row['sha256']}.jpg")
        self.put([picture(color="blue")])
        self.assertIsNone(reader.published_thumbnail_url(ITEM, root=self.root))
        self.assertIsNone(reader.read_original(ITEM, row["sha256"], root=self.root))

    def test_read_retries_during_manifest_replacement(self):
        self.put([picture()])
        replacement = picture(color="blue")
        real = reader._blob
        called = 0

        def race(*args):
            nonlocal called
            value = real(*args)
            called += 1
            if called == 1:
                self.put([replacement])
            return value

        with patch.object(reader, "_blob", side_effect=race):
            self.assertEqual(reader.read_original(ITEM, root=self.root).content, replacement)
        self.assertEqual(called, 2)

    @unittest.skipIf(os.name == "nt", "Symlink creation requires Windows privileges")
    def test_symlink_blob_is_not_followed(self):
        row = self.put([picture()])[0]
        blob = self.cache.directory(ITEM) / filename(row)
        other = self.root / "other"
        blob.rename(other)
        blob.symlink_to(other)
        self.assertIsNone(reader.read_original(ITEM, root=self.root))
        self.assertEqual(reader.gallery_info(ITEM, root=self.root)["state"], "unavailable")

    def status(self, **overrides):
        self.cache.status(dict(catalog=20, known=18, with_photos=17, empty=0, missing_files=0,
                               current=18, published=17, pending=0, bytes=123, quota=10000,
                               finished_at=NOW, complete=True) | overrides)
        return reader.status_snapshot(root=self.root, now=NOW)

    def test_status_uses_total_empty_not_cycle_empty(self):
        self.assertEqual(reader.status_snapshot(root=self.root, now=NOW)["status"], "unknown")
        info = self.status()
        self.assertEqual(info["status"], "warning")
        self.assertEqual(info["counts"]["empty"], 1)
        self.assertEqual(info["counts"]["waiting"], 2)
        self.assertEqual(self.status(catalog=18)["status"], "ok")

    def test_status_stale_error_and_malformed(self):
        info = self.status(catalog=18, finished_at=NOW-901)
        self.assertTrue(info["stale"])
        self.assertEqual(info["status"], "warning")
        info = self.status(complete=False, error="do-not-expose-this")
        self.assertEqual(info["status"], "error")
        self.assertNotIn("do-not-expose-this", json.dumps(info))
        self.assertEqual(self.status(known=21)["status"], "unknown")
        self.assertEqual(self.status(finished_at=NOW+61)["status"], "unknown")

    def test_runtime_switch(self):
        with patch.dict(os.environ, {"ECZ_PRODUCTION_MODE": "runtime"}):
            self.assertTrue(reader.enabled())
        with patch.dict(os.environ, {"ECZ_PRODUCTION_MODE": ""}):
            self.assertFalse(reader.enabled())

    def test_compose_uses_external_read_only_volume(self):
        base = Path(__file__).resolve().parents[1]
        for name in ("web", "bot"):
            content = (base / f"deploy/production/compose.{name}.yml").read_text()
            self.assertIn("image_cache_readonly:/var/lib/ecz-images:ro", content)
            self.assertIn("image_cache_readonly:\n    external: true", content)
            self.assertIn("ecz_bot_production_image_cache", content)
            self.assertIn("read_only: true", content)
