"""Регрессии точки отсчёта уведомлений — без живой PostgreSQL/Telegram API."""
import importlib.util
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("_ecz_notify_cutover", ROOT / "run_stock_notifications.py")
cli = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cli)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.patcher = patch.object(cli, "ROOT", self.root)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def write(self, line):
        (self.root / ".env.notifications").write_text(line, encoding="utf-8")

    def test_01_valid_checkpoint(self):
        self.write("TEST_TELEGRAM_IDS=919216205\nSTOCK_NOTIFY_START_AFTER_ID=216\n")
        self.assertEqual(cli.notification_watermark(), 216)

    def test_02_missing_fails_closed(self):
        self.write("TEST_TELEGRAM_IDS=919216205\n")
        with self.assertRaisesRegex(RuntimeError, "STOCK_NOTIFY_START_AFTER_ID"):
            cli.notification_watermark()

    def test_03_invalid_values_fail(self):
        for value in ("-1", "abc", "１", "9223372036854775808"):
            with self.subTest(value=value):
                self.write("STOCK_NOTIFY_START_AFTER_ID=" + value + "\n")
                with self.assertRaises(RuntimeError):
                    cli.notification_watermark()

    def test_04_zero_valid_for_new_database(self):
        self.write("STOCK_NOTIFY_START_AFTER_ID=0\n")
        self.assertEqual(cli.notification_watermark(), 0)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_05_queue_only_after_baseline(self):
        from app.services import stock_notification_service as service
        session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [10])))
        result = await service.enqueue_new_availability(
            session, now=datetime(2026, 11, 10, tzinfo=timezone.utc), min_event_id=216,
        )
        self.assertEqual(result, 1)
        stmt = session.scalars.await_args.args[0]
        sql = stmt.compile(dialect=postgresql.dialect())
        self.assertIn("stock_warehouse_events.id >", str(sql))
        self.assertIn(216, sql.params.values())
        self.assertIn("ON CONFLICT", str(sql))

    async def test_06_negative_watermark_denied(self):
        from app.services import stock_notification_service as service
        with self.assertRaises(ValueError):
            await service.enqueue_new_availability(None, min_event_id=-1)

    async def test_07_payload_existing_job_before_cutover_skipped(self):
        from app.services import stock_notification_service as service
        job = SimpleNamespace(id=12)
        client = SimpleNamespace(id=172, registration_status="active", telegram_id=919216205)
        product = SimpleNamespace(name="test")
        event = SimpleNamespace(id=213, moysklad_id="id", warehouse_code="main",
                                detected_at=datetime(2026, 11, 10, tzinfo=timezone.utc), event_type="became_available")
        item = SimpleNamespace(free_on_hand=5)
        session = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(first=lambda: (job, client, product, event, item))),
            scalar=AsyncMock(return_value=99),
        )
        result = await service.delivery_payload(
            session, 12, "tok", now=event.detected_at, min_event_id=216
        )
        self.assertIsNone(result)

    async def test_08_payload_new_job_after_cutover_allowed(self):
        from app.services import stock_notification_service as service
        job = SimpleNamespace(id=12)
        client = SimpleNamespace(id=172, registration_status="active", telegram_id=919216205)
        product = SimpleNamespace(name="test")
        event = SimpleNamespace(id=217, moysklad_id="id", warehouse_code="main",
                                detected_at=datetime(2026, 11, 10, tzinfo=timezone.utc), event_type="became_available")
        item = SimpleNamespace(free_on_hand=5)
        session = SimpleNamespace(
            execute=AsyncMock(return_value=SimpleNamespace(first=lambda: (job, client, product, event, item))),
            scalar=AsyncMock(return_value=99),
        )
        result = await service.delivery_payload(
            session, 12, "tok", now=event.detected_at, min_event_id=216
        )
        self.assertIsNotNone(result)
        self.assertEqual(result.telegram_id, 919216205)


if __name__ == "__main__":
    unittest.main()
