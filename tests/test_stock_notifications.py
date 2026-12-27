"""Проверки outbox и политики тестовой доставки. Без PostgreSQL/Telegram API."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql

from app.db.database import async_session_factory, engine
from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_notification import StockNotification
from app.models.stock_subscription import StockSubscription
from app.models.stock_warehouse import (
    RESTOCK_EVENT, WarehouseStockEvent, WarehouseStockItem, WarehouseStockSyncState,
)
from app.services import stock_notification_service as service
from tests.db_safety import assert_test_database, database_test

NOW = datetime(2026, 11, 2, 8, 30, tzinfo=timezone.utc)


def fake_delivery(**kwargs):
    values = dict(notification_id=99, token="test-token", telegram_id=919216205,
                  product_name="Молоко 2,5% 1л", warehouse_code="sample", quantity=Decimal("12.500"),
                  event_detected_at=NOW)
    values.update(kwargs)
    return service.Delivery(**values)


def fake_session(*, scalars=None, scalar=None, first=None):
    s = Mock()
    s.scalars = AsyncMock(return_value=SimpleNamespace(
        all=lambda: list(scalars or []), first=lambda: first))
    s.scalar = AsyncMock(return_value=scalar)
    s.execute = AsyncMock(return_value=SimpleNamespace(
        first=lambda: first, all=lambda: list(scalars or [])))
    return s


class SchemaAndFormatTests(unittest.TestCase):
    def test_01_unique_event_and_client(self):
        unique = [x for x in StockNotification.__table__.constraints if isinstance(x, UniqueConstraint)]
        self.assertTrue(any({c.name for c in u.columns} == {"event_id", "client_id"} for u in unique))

    def test_02_status_check(self):
        checks = [str(x.sqltext) for x in StockNotification.__table__.constraints if isinstance(x, CheckConstraint)]
        self.assertTrue(any("sending" in x and "skipped" in x for x in checks))

    def test_03_event_fk(self):
        fk = {f"{x.parent.name}:{x.column.table.name}" for x in StockNotification.__table__.foreign_keys}
        self.assertEqual(fk, {"event_id:stock_warehouse_events", "client_id:clients"})

    def test_04_format_quantity(self):
        self.assertEqual(service.quantity_text(Decimal("0.500000")), "0,5")
        self.assertEqual(service.quantity_text(Decimal("40.000000")), "40")

    def test_05_correct_warehouse_text(self):
        text = service.format_stock_message(fake_delivery())
        self.assertIn("Образцовый", text)
        self.assertIn("12,5", text)
        self.assertIn("Молоко", text)
        self.assertNotIn("Основной склад", text)

    def test_06_bad_warehouse_fails(self):
        with self.assertRaises(ValueError):
            service.format_stock_message(fake_delivery(warehouse_code="other"))

    def test_07_no_markup_injection(self):
        self.assertIn("<test>", service.format_stock_message(fake_delivery(product_name="<test>")))


class EnqueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_08_prepare_returns_insert_count(self):
        session = fake_session(scalars=[11, 12])
        result = await service.enqueue_new_availability(session, now=NOW)
        self.assertEqual(result, 2)
        compiled = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
        sql = str(compiled)
        self.assertIn("ON CONFLICT ON CONSTRAINT uq_stock_notification_event_client DO NOTHING", sql)
        self.assertIn("stock_warehouse_events", sql)
        self.assertIn("stock_subscriptions", sql)
        self.assertIn("warehouse_code", sql)
        self.assertIn("clients.registration_status", sql)
        self.assertIn("created_at <=", sql)
        self.assertIn("became_available", compiled.params.values())

    async def test_09_24h_cutoff(self):
        s = fake_session()
        await service.enqueue_new_availability(s, now=NOW)
        p = s.scalars.await_args.args[0].compile(dialect=postgresql.dialect()).params
        self.assertIn(NOW - timedelta(hours=24), p.values())

    async def test_10_same_event_not_repeated_db_unique(self):
        s = fake_session(scalars=[])
        self.assertEqual(await service.enqueue_new_availability(s, now=NOW), 0)

    async def test_11_queue_summary(self):
        s = fake_session(scalars=[("pending", 2), ("sent", 1)])
        self.assertEqual(await service.count_queue(s), {"pending": 2, "sent": 1})


class ClaimTests(unittest.IsolatedAsyncioTestCase):
    async def test_12_empty_allowlist_denied(self):
        with self.assertRaises(ValueError):
            await service.claim_delivery(fake_session(), frozenset(), now=NOW)

    async def test_13_no_jobs(self):
        s = fake_session(first=None)
        self.assertIsNone(await service.claim_delivery(s, frozenset({919216205}), now=NOW))

    async def test_14_claim_has_lock_and_allowlist(self):
        job = SimpleNamespace(id=77, status="pending", lock_token=None, locked_until=None, attempts=0)
        s = fake_session(first=job)
        id_, token = await service.claim_delivery(s, frozenset({919216205}), now=NOW)
        self.assertEqual(id_, 77)
        self.assertEqual(job.status, "sending")
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.lock_token, token)
        self.assertEqual(job.locked_until, NOW + timedelta(seconds=120))
        query = s.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
        self.assertIn("SKIP LOCKED", str(query))
        self.assertIn("919216205", str(list(query.params.values())))


class PayloadTests(unittest.IsolatedAsyncioTestCase):
    def rows(self, *, status="active", free=3, detected=NOW, event_type="became_available"):
        job = SimpleNamespace(id=99, status="sending")
        client = SimpleNamespace(id=172, telegram_id=919216205, registration_status=status)
        item = SimpleNamespace(name="Кокосовое молоко")
        event = SimpleNamespace(moysklad_id="p1", warehouse_code="main", event_type=event_type, detected_at=detected)
        wh = SimpleNamespace(free_on_hand=Decimal(free))
        return job, client, item, event, wh

    async def test_15_success(self):
        s = fake_session(first=self.rows(), scalar=1)
        result = await service.delivery_payload(s, 99, "t", now=NOW)
        self.assertEqual(result.telegram_id, 919216205)
        self.assertEqual(result.warehouse_code, "main")
        self.assertEqual(result.item_id, "p1")

    async def test_16_no_active_client(self):
        s = fake_session(first=self.rows(status="rejected"), scalar=1)
        self.assertIsNone(await service.delivery_payload(s, 99, "t", now=NOW))

    async def test_17_unsubscribed(self):
        s = fake_session(first=self.rows(), scalar=None)
        self.assertIsNone(await service.delivery_payload(s, 99, "t", now=NOW))

    async def test_18_stock_exhausted(self):
        s = fake_session(first=self.rows(free=0), scalar=1)
        self.assertIsNone(await service.delivery_payload(s, 99, "t", now=NOW))

    async def test_19_expired(self):
        s = fake_session(first=self.rows(detected=NOW - timedelta(days=2)), scalar=1)
        self.assertIsNone(await service.delivery_payload(s, 99, "t", now=NOW))

    async def test_20_increase_not_delivered(self):
        s = fake_session(first=self.rows(event_type="availability_increased"), scalar=1)
        self.assertIsNone(await service.delivery_payload(s, 99, "t", now=NOW))

    async def test_21_no_job(self):
        self.assertIsNone(await service.delivery_payload(fake_session(), 99, "t", now=NOW))


@database_test
class WarehouseFreshnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_payload_checks_current_snapshot_for_the_event_warehouse(self):
        assert_test_database(engine)
        try:
            async with async_session_factory() as session:
                item_id = str(uuid4())
                telegram_id = 8_000_000_000_000 + uuid4().int % 1_000_000_000_000
                client = Client(telegram_id=telegram_id, registration_status="active")
                session.add_all([
                    client,
                    StockItem(moysklad_id=item_id, name="Тестовый товар", stock=5, reserve=0, free_on_hand=5),
                ])
                await session.flush()
                event = WarehouseStockEvent(moysklad_id=item_id, warehouse_code="sample",
                                            event_type=RESTOCK_EVENT, quantity_before=0, quantity_after=5,
                                            detected_at=NOW - timedelta(minutes=5))
                stock = WarehouseStockItem(moysklad_id=item_id, warehouse_code="sample", stock=5, reserve=0,
                                           free_on_hand=5, last_seen_at=NOW - timedelta(minutes=31))
                session.add_all([
                    event, stock,
                    StockSubscription(client_id=client.id, moysklad_id=item_id, warehouse_code="sample",
                                      created_at=NOW - timedelta(hours=1)),
                ])
                await session.flush()
                job = StockNotification(event_id=event.id, client_id=client.id, status="sending", lock_token="test")
                session.add(job)
                sample = await session.get(WarehouseStockSyncState, "sample")
                if sample is None:
                    sample = WarehouseStockSyncState(warehouse_code="sample", last_item_count=1)
                    session.add(sample)
                sample.completed_runs = 1
                sample.last_completed_at = stock.last_seen_at
                await session.flush()

                self.assertIsNone(await service.delivery_payload(session, job.id, "test", now=NOW))

                sample.last_completed_at = NOW - timedelta(minutes=10)
                await session.flush()
                self.assertIsNone(await service.delivery_payload(session, job.id, "test", now=NOW))

                stock.last_seen_at = sample.last_completed_at
                await session.flush()
                payload = await service.delivery_payload(session, job.id, "test", now=NOW)
                self.assertEqual(payload.quantity, Decimal(5))
                self.assertEqual(payload.warehouse_code, "sample")
        finally:
            await engine.dispose()


class MarkTests(unittest.IsolatedAsyncioTestCase):
    def job(self, attempts=1):
        return SimpleNamespace(status="sending", attempts=attempts, lock_token="token", locked_until=NOW,
                               sent_at=None, last_error=None, next_attempt_at=NOW)

    async def test_22_sent(self):
        j = self.job()
        self.assertTrue(await service.mark_delivery(fake_session(scalar=j), 1, "token", "sent", now=NOW))
        self.assertEqual(j.status, "sent")
        self.assertEqual(j.sent_at, NOW)
        self.assertIsNone(j.lock_token)

    async def test_23_retry_exponential(self):
        j = self.job(attempts=2)
        await service.mark_delivery(fake_session(scalar=j), 1, "token", "failed", now=NOW)
        self.assertEqual(j.status, "failed")
        self.assertEqual(j.next_attempt_at, NOW + timedelta(seconds=60))

    async def test_24_retry_after(self):
        j = self.job()
        await service.mark_delivery(fake_session(scalar=j), 1, "token", "failed", retry_after=120, now=NOW)
        self.assertEqual(j.next_attempt_at, NOW + timedelta(seconds=120))

    async def test_25_max_attempts(self):
        j = self.job(attempts=4)
        await service.mark_delivery(fake_session(scalar=j), 1, "token", "failed", error="x", now=NOW)
        self.assertEqual(j.status, "skipped")

    async def test_26_failed_lookup(self):
        self.assertFalse(await service.mark_delivery(fake_session(), 1, "token", "sent"))

    async def test_27_bad_state(self):
        with self.assertRaises(ValueError):
            await service.mark_delivery(fake_session(), 1, "token", "pending")


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_28_no_job_no_telegram(self):
        bot = Mock(send_message=AsyncMock())
        fake_factory = MagicMock()
        fake_factory.return_value.__aenter__.return_value = MagicMock()
        with patch.object(service, "claim_delivery", new_callable=AsyncMock, return_value=None):
            self.assertIsNone(await service.deliver_one(bot, fake_factory, frozenset({919216205})))
        bot.send_message.assert_not_awaited()

    async def test_29_sender_enforces_allowlist(self):
        bot = Mock(send_message=AsyncMock())
        factory = MagicMock()
        factory.return_value.__aenter__.return_value = MagicMock()
        factory.return_value.__aenter__.return_value.scalar = AsyncMock(return_value="subscription")
        with (patch.object(service, "claim_delivery", new_callable=AsyncMock, return_value=(99, "t")),
              patch.object(service, "delivery_payload", new_callable=AsyncMock, return_value=fake_delivery(telegram_id=123)),
              patch.object(service, "mark_delivery", new_callable=AsyncMock, return_value=True) as mark):
            self.assertEqual(await service.deliver_one(bot, factory, frozenset({919216205})), "skipped")
            bot.send_message.assert_not_awaited()
            self.assertEqual(mark.await_args.args[3], "skipped")

    async def test_subscription_restock_opens_product_and_app(self):
        bot = Mock(send_message=AsyncMock())
        factory = MagicMock()
        session = MagicMock()
        session.scalar = AsyncMock(return_value="subscription")
        factory.return_value.__aenter__.return_value = session
        payload = fake_delivery(item_id="f325caf9-20b0-11ee-0a80-13e3000ff1d2")
        app_url = "https://example.org/app"
        ios_url = "https://example.org/ios"
        with (patch.object(service, "claim_delivery", new_callable=AsyncMock, return_value=(99, "t")),
              patch.object(service, "delivery_payload", new_callable=AsyncMock, return_value=payload),
              patch.object(service, "mark_delivery", new_callable=AsyncMock, return_value=True)):
            self.assertEqual(await service.deliver_one(
                bot, factory, frozenset({payload.telegram_id}), app_url=app_url, app_url_ios=ios_url,
            ), "sent")
        rows = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(rows[0][0].callback_data, f"ux:litem:{payload.item_id}")
        self.assertEqual(rows[1][0].url, app_url)
        self.assertEqual(rows[2][0].url, ios_url)
        self.assertEqual(rows[3][0].callback_data, f"rq:new:{payload.item_id}")


if __name__ == "__main__":
    unittest.main()
