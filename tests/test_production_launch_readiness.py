"""D7.1 aggregate readiness and fail-closed classification."""
import unittest
from copy import deepcopy

from app.production_launch_readiness import assess, validate_environment, LaunchError


class LaunchReadinessTests(unittest.TestCase):
    def setUp(self):
        self.stock = {"fresh": True}
        self.images = {"status": "ok", "stale": False, "counts": {
            "catalog": 10, "missing_files": 0, "published": 5, "waiting": 0,
            "pending": 0, "bytes": 1000, "quota": 10000}}
        self.counts = {"catalog": 10, "pending": 0, "sending": 0, "failed": 0, "clients": 0}

    def report(self, busy=False):
        return assess(self.stock, self.images, self.counts, busy)

    def test_ready(self):
        self.assertEqual(self.report(), {"ready": True, "blockers": [], "warnings": []})

    def test_empty_rehearsal_blocks(self):
        self.stock = None
        self.images = {"status": "unknown", "counts": None}
        self.assertFalse(self.report()["ready"])
        self.assertEqual(len(self.report()["blockers"]), 2)

    def test_stale_stock_and_images(self):
        self.stock["fresh"] = False
        self.images["stale"] = True
        self.assertEqual(len(self.report()["blockers"]), 2)

    def test_partial_images_warn_not_block(self):
        self.images["status"] = "warning"
        self.images["counts"]["waiting"] = 4
        self.images["counts"]["pending"] = 1
        self.assertTrue(self.report()["ready"])
        self.assertEqual(len(self.report()["warnings"]), 1)

    def test_bad_cache_states_block(self):
        original = deepcopy(self.images)
        for key, value in (("missing_files", 1), ("published", 0), ("bytes", 10001)):
            self.images = deepcopy(original)
            self.images["counts"][key] = value
            self.assertFalse(self.report()["ready"])
        self.images = original
        self.images["status"] = "error"
        self.assertFalse(self.report()["ready"])

    def test_pending_sending_failed_and_polling_lock_block(self):
        self.assertFalse(self.report(True)["ready"])
        for key in ("pending", "sending", "failed"):
            self.counts[key] = 1
            self.assertFalse(self.report()["ready"])
            self.counts[key] = 0

    def test_catalog_empty_and_existing_client_warning(self):
        self.counts["catalog"] = 0
        self.assertFalse(self.report()["ready"])
        self.counts["catalog"] = 10
        self.counts["clients"] = 1
        self.assertTrue(self.report()["ready"])
        self.assertTrue(self.report()["warnings"])

    def test_activation_and_credentials_denied(self):
        good = {"ECZ_PRODUCTION_MODE": "runtime", "ECZ_LAUNCH_CHECK_MODE": "read-only"}
        validate_environment(good)
        for key in ("BOT_TOKEN", "MOYSKLAD_TOKEN", "ECZ_IMAGE_UPLOAD_TOKEN",
                    "ECZ_BOT_ACTIVATION", "ECZ_BOT_PILOT_IDS"):
            with self.assertRaises(LaunchError) as error:
                validate_environment(dict(good, **{key: "secret-no-print"}))
            self.assertNotIn("secret-no-print", str(error.exception))
        with self.assertRaises(LaunchError):
            validate_environment({})
