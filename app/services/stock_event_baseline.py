"""Do not turn a long outage into fresh stock arrival notifications."""
from datetime import datetime, timedelta, timezone

MAX_EVENT_BASELINE_AGE = timedelta(hours=24)


def recent_event_baseline(completed_runs: int, last_completed_at: datetime | None, now: datetime) -> bool:
    if completed_runs <= 0 or last_completed_at is None:
        return False
    if last_completed_at.tzinfo is None or now.tzinfo is None:
        return False
    gap = now - last_completed_at
    return timedelta(0) <= gap <= MAX_EVENT_BASELINE_AGE
