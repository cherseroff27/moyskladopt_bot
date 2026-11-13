"""Регрессии политики согласия и персональной очереди."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex

from app.handlers.client_ui import _personal_alert_view
from app.models.personal_stock_preference import PersonalStockPreference
from app.models.stock_notification import StockNotification
from app.services.personal_stock_service import fresh_stock, may_contact, save_preference
from app.services.purchase_profile_service import CatalogItem
from app.services.stock_notification_service import claim_delivery

NOW = datetime(2026, 11, 13, 9, tzinfo=timezone.utc)


class PersonalPolicyTests(unittest.TestCase):
    def test_consent_is_off_by_default_and_only_covers_new_events(self):
        pref = PersonalStockPreference(client_id=1, interval_hours=24)
        self.assertFalse(may_contact(pref, NOW, NOW))
        pref.enabled_since = NOW
        self.assertFalse(may_contact(pref, NOW - timedelta(seconds=1), NOW))
        self.assertTrue(may_contact(pref, NOW, NOW))

    def test_interval_is_shared_between_warehouses(self):
        pref = PersonalStockPreference(client_id=1, interval_hours=72,
                                       enabled_since=NOW - timedelta(days=7), last_contact_at=NOW)
        self.assertFalse(may_contact(pref, NOW, NOW + timedelta(hours=71)))
        self.assertTrue(may_contact(pref, NOW, NOW + timedelta(hours=72)))

    def test_snapshot_must_be_fresh_and_positive_at_the_event_warehouse(self):
        item = CatalogItem('item', 'Товар', None, {'main': Decimal(4), 'sample': Decimal(0)})
        self.assertTrue(fresh_stock(item, 'main', {'main': NOW}, NOW))
        self.assertFalse(fresh_stock(item, 'sample', {'sample': NOW}, NOW))
        self.assertFalse(fresh_stock(item, 'main', {'main': NOW - timedelta(minutes=31)}, NOW))
        self.assertFalse(fresh_stock(item, 'main', {'main': NOW + timedelta(seconds=1)}, NOW))

    def test_db_enforces_one_open_personal_job_per_client(self):
        index = next(i for i in StockNotification.__table__.indexes if i.name == 'uq_personal_stock_open_client')
        ddl = str(CreateIndex(index).compile(dialect=postgresql.dialect()))
        self.assertIn('UNIQUE INDEX', ddl)
        self.assertIn("WHERE source = 'personal' AND status IN ('pending', 'sending')", ddl)

    def test_settings_require_an_explicit_frequency_choice(self):
        message, keyboard = _personal_alert_view(None)
        self.assertIn('Выключены', message)
        self.assertIn('Выбор частоты включает', message)
        self.assertEqual([row[0].callback_data for row in keyboard.inline_keyboard],
                         ['ux:alert:24', 'ux:alert:72', 'ux:business:1'])


class PersonalServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_reenable_resets_consent_date_but_not_last_contact(self):
        pref = PersonalStockPreference(client_id=1, interval_hours=24, enabled_since=NOW, last_contact_at=NOW)
        session = SimpleNamespace(execute=AsyncMock(), get=AsyncMock(return_value=pref))
        await save_preference(session, 1, 72)
        self.assertEqual(pref.enabled_since, NOW)
        await save_preference(session, 1, None)
        self.assertIsNone(pref.enabled_since)
        with patch("app.services.personal_stock_service.datetime") as clock:
            clock.now.return_value = NOW + timedelta(seconds=1)
            await save_preference(session, 1, 24)
        self.assertEqual(pref.enabled_since, NOW + timedelta(seconds=1))
        self.assertEqual(pref.last_contact_at, NOW)

    async def test_expired_personal_lease_is_not_retried(self):
        session = MagicMock()
        session.execute = AsyncMock()
        session.scalars = AsyncMock(return_value=SimpleNamespace(first=lambda: None))
        self.assertIsNone(await claim_delivery(session, frozenset({123}), now=NOW))
        cleanup = session.execute.await_args.args[0].compile(dialect=postgresql.dialect())
        claim = session.scalars.await_args.args[0].compile(dialect=postgresql.dialect())
        self.assertIn('personal', cleanup.params.values())
        self.assertIn('subscription', claim.params.values())
