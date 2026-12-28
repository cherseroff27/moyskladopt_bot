"""Production notification cutover: only synthetic IDs; no Telegram API."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from app.db.database import async_session_factory, engine
from app.models.client import Client
from app.models.stock import StockItem
from app.models.stock_notification import StockNotification
from app.models.stock_warehouse import RESTOCK_EVENT, WarehouseStockEvent
from app.services import stock_notification_service as service
from tests.db_safety import assert_test_database, database_test

NOW = datetime(2026, 11, 2, 8, 30, tzinfo=timezone.utc)


class ProductionClaimBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_claim_and_expired_lease_cleanup_are_cutover_scoped(self):
        from sqlalchemy.dialects import postgresql
        s = Mock()
        s.execute = AsyncMock()
        s.scalars = AsyncMock(return_value=SimpleNamespace(first=lambda: None))
        self.assertIsNone(await service.claim_delivery(
            s, frozenset({123}), now=NOW, production_cutoff=(42, NOW)))
        for call in (s.execute.await_args, s.scalars.await_args):
            statement = call.args[0]
            compiled = statement.compile(dialect=postgresql.dialect())
            self.assertIn("stock_warehouse_events.id >", str(compiled))
            self.assertIn("stock_warehouse_events.detected_at >=", str(compiled))
            self.assertIn(42, compiled.params.values())


@database_test
class ProductionClaimIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_jobs_untouched_and_ambiguous_send_not_reclaimed(self):
        assert_test_database(engine)
        try:
            async with async_session_factory() as session:
                item = str(uuid4())
                telegram = 8_000_000_000_000 + uuid4().int % 1_000_000_000_000
                client = Client(telegram_id=telegram, registration_status="active")
                session.add_all([client, StockItem(moysklad_id=item, name="Тест", stock=5,
                                                   reserve=0, free_on_hand=5)])
                await session.flush()

                async def add_job(detected, status="pending"):
                    event = WarehouseStockEvent(moysklad_id=item, warehouse_code="sample",
                                                event_type=RESTOCK_EVENT, quantity_before=0,
                                                quantity_after=5, detected_at=detected)
                    session.add(event)
                    await session.flush()
                    job = StockNotification(event_id=event.id, client_id=client.id, status=status,
                                            next_attempt_at=NOW - timedelta(minutes=5))
                    if status == "sending":
                        job.attempts = 1
                        job.lock_token = "unknown"
                        job.locked_until = NOW - timedelta(minutes=1)
                    session.add(job)
                    await session.flush()
                    return event, job

                start = NOW - timedelta(minutes=10)
                watermark, old_id = await add_job(NOW - timedelta(minutes=5))
                _, old_time = await add_job(start - timedelta(seconds=1))
                _, uncertain = await add_job(NOW - timedelta(minutes=4), "sending")
                _, new = await add_job(NOW - timedelta(minutes=3))
                result = await service.claim_delivery(
                    session, frozenset({telegram}), now=NOW,
                    production_cutoff=(watermark.id, start))
                self.assertEqual(result[0], new.id)
                await session.refresh(uncertain)
                self.assertEqual(uncertain.status, "skipped")
                self.assertEqual(old_id.status, "pending")
                self.assertEqual(old_time.status, "pending")
                await session.rollback()
        finally:
            await engine.dispose()

