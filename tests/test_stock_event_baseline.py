"""An old stock snapshot must not turn a backlog into new notifications."""
import unittest
from datetime import datetime, timedelta, timezone

from app.services.stock_event_baseline import recent_event_baseline


class EventBaselineTests(unittest.TestCase):
    def test_recent_and_outdated_snapshots(self):
        now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)
        self.assertTrue(recent_event_baseline(1, now - timedelta(minutes=9), now))
        self.assertFalse(recent_event_baseline(85, now - timedelta(days=22), now))
        self.assertFalse(recent_event_baseline(0, now, now))
        self.assertFalse(recent_event_baseline(85, now + timedelta(minutes=1), now))
