"""Old test sends must not suppress a new production low-stock alert."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy.dialects import postgresql

from app.services.low_stock_notification_service import low_stock_candidates, low_stock_details
from app.services.low_stock_policy import LowStockPolicy
from run_production_transfer_rehearsal import cutover_sql


NOW = datetime(2026, 12, 4, tzinfo=timezone.utc)


class ProductionNotificationCutoverTests(unittest.TestCase):
    def test_historical_delivery_excluded_from_low_stock_cooldown(self):
        query = low_stock_candidates(LowStockPolicy(), frozenset({123}),
                                     now=NOW, cutoff=NOW - timedelta(days=1), min_event_id=1430)
        compiled = query.compile(dialect=postgresql.dialect())
        self.assertIn("stock_warehouse_events_1.id >", str(compiled))
        self.assertGreaterEqual(list(compiled.params.values()).count(1430), 2)

    def test_cutover_resets_only_personal_contact_cooldown(self):
        sql = cutover_sql("ecz_stage_" + "a" * 16)
        self.assertIn("UPDATE personal_stock_preferences SET last_contact_at = NULL", sql)
        self.assertNotIn("DELETE FROM stock_notifications", sql)
        self.assertNotIn("UPDATE stock_notifications SET status = 'sent'", sql)


class LowStockDeliveryCutoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_rechecks_cooldown_using_same_event_watermark(self):
        session = SimpleNamespace(scalar=AsyncMock(return_value=1), execute=AsyncMock(return_value=Mock(
            one_or_none=lambda: None)))
        event = SimpleNamespace(moysklad_id="00000000-0000-0000-0000-000000000003",
                                warehouse_code="main", quantity_before=Decimal(10),
                                quantity_after=Decimal(3), detected_at=NOW,
                                event_type="availability_decreased")
        result = await low_stock_details(session, 1, event, LowStockPolicy(), NOW, min_event_id=1430)
        self.assertIsNone(result)
        query = session.execute.call_args.args[0]
        compiled = query.compile(dialect=postgresql.dialect())
        self.assertIn("stock_warehouse_events_1.id >", str(compiled))
        self.assertIn(1430, compiled.params.values())
