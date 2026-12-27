import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from sqlalchemy.dialects import postgresql

from app.integrations.moysklad.stock import StockRow
from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
from app.services.low_stock_notification_service import LowStockDetails, low_stock_candidates
from app.services.low_stock_policy import DECREASE_EVENT, LowStockPolicy
from app.services.stock_notification_service import Delivery, format_stock_message, low_stock_keyboard
from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot

NOW = datetime(2026, 11, 13, 8, tzinfo=timezone.utc)
ITEM_ID = "00000000-0000-0000-0000-000000000003"


class LowStockTests(unittest.TestCase):
    def test_threshold_and_percentage_must_both_match(self):
        policy = LowStockPolicy()
        for before, after, eligible in [(10, 5, True), (20, 6, False), (9, 5, False),
                                        (10, 0, False), (4, 5, False), (6, 3, True)]:
            with self.subTest(before=before, after=after):
                self.assertEqual(policy.qualifies(Decimal(before), Decimal(after), None), eligible)

    def test_unit_threshold_and_configurable_cooldown(self):
        policy = LowStockPolicy(limits_by_unit={"кг": Decimal("2.5")}, cooldown_hours=72)
        self.assertFalse(policy.qualifies(Decimal(8), Decimal(3), " КГ "))
        self.assertTrue(policy.qualifies(Decimal(8), Decimal(3), "шт"))
        self.assertEqual(policy.cooldown, timedelta(hours=72))

    def test_message_uses_confirmed_quantity_and_action_buttons(self):
        payload = Delivery(1, "token", 123, "Бриошь", "sample", Decimal("1.25"), NOW,
                           LowStockDetails(ITEM_ID, Decimal(8), "ящ", NOW, True))
        message = format_stock_message(payload)
        for value in ("ТЕСТ ЕЦЗ", "Образцовый рынок", "1,25 ящ", "11:00 МСК"):
            self.assertIn(value, message)
        keyboard = low_stock_keyboard(ITEM_ID, "https://example.org/app")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, f"ux:litem:{ITEM_ID}")
        self.assertEqual(keyboard.inline_keyboard[1][0].url, "https://example.org/app")
        self.assertEqual(keyboard.inline_keyboard[2][0].callback_data, f"rq:new:{ITEM_ID}")
        self.assertEqual(len(low_stock_keyboard(ITEM_ID, None).inline_keyboard), 2)

    def test_candidates_filter_by_subscription_warehouse_and_allowlist(self):
        query = low_stock_candidates(LowStockPolicy(), frozenset({123}), now=NOW,
                                     cutoff=NOW - timedelta(days=1), min_event_id=216)
        compiled = query.compile(dialect=postgresql.dialect())
        self.assertIn("stock_subscriptions.warehouse_code = stock_warehouse_events.warehouse_code", str(compiled))
        self.assertIn("stock_subscriptions.created_at <= stock_warehouse_events.detected_at", str(compiled))
        self.assertIn(DECREASE_EVENT, compiled.params.values())
        self.assertIn(216, compiled.params.values())


class LowStockSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_positive_decrease_on_the_affected_warehouse_is_recorded(self):
        previous = [
            SimpleNamespace(moysklad_id=ITEM_ID, warehouse_code=code, free_on_hand=Decimal(10))
            for code in ("main", "sample")
        ]
        states = [SimpleNamespace(warehouse_code=code, completed_runs=2,
                                  last_completed_at=datetime.now(timezone.utc))
                  for code in ("main", "sample")]
        session = SimpleNamespace(
            scalars=AsyncMock(side_effect=[Mock(all=lambda: previous), Mock(all=lambda: states)]),
            add=Mock(),
        )
        result = await sync_warehouse_snapshot(
            session, [StockRow(ITEM_ID, "Бриошь", Decimal(4), Decimal(0))],
            [WarehouseQuantity(ITEM_ID, "sample", Decimal(4), Decimal(0))], apply=False,
        )
        self.assertEqual([(event.kind, event.warehouse_code, event.before, event.after) for event in result.events],
                         [(DECREASE_EVENT, "sample", 10, 4)])
        session.add.assert_not_called()
