"""Read-only operational dashboard. No remote probes, secrets or customer records."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re

from sqlalchemy import and_, func, or_, select, text

from app.core.runtime_status import COUNTERS, RUNTIME_DIR
from app.core.trading_points import WAREHOUSE_NAMES
from app.db.database import async_session_factory
from app.models.client import Client
from app.models.product_classification import ClassificationProduct
from app.models.stock_notification import StockNotification
from app.models.stock_warehouse import WarehouseStockSyncState, WAREHOUSE_CODES
from app.models.supply_request import SupplyRequest
from app.services.product_classification_service import classification_summary
from app.services.stock_warehouse_sync_service import STOCK_FRESHNESS

logger = logging.getLogger(__name__)
NOTIFY_STATES = ("pending", "sending", "failed", "sent", "skipped")
SERVICES = ("bot", "stock", "images", "web", "thumbnails")
JOBS = ("catalog", "backup")


def _stamp(value):
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_stamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _safe_stamp(value, now):
    dt = _parse_stamp(value)
    return _stamp(dt) if dt and dt <= now else None


def _age(stamp, now):
    return now - stamp if stamp and stamp <= now else None


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _read_record(path: Path) -> dict:
    try:
        with path.open("rb") as handle:
            raw = handle.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return {}
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _cycle(runtime, service, record, now):
    data = _read_record(runtime / f"{service}_cycle.json")
    pid = _count(record.get("pid"))
    started = _parse_stamp(record.get("started_at"))
    observed = _parse_stamp(data.get("updated_at"))
    # Old status from a previous child process must not be presented as current.
    if (not pid or data.get("pid") != pid or not started or not observed
            or observed < started or observed > now):
        return None
    result = data.get("last_result")
    result = result if result in ("ok", "partial", "error") else None
    phase = data.get("phase")
    if phase not in ("waiting", "running"):
        return None
    # A running phase is not proof of success; unusually long cycles are flagged.
    interval = _count(data.get("interval_minutes"))
    age = now - observed
    limit = (timedelta(hours=2) if service == "images" else timedelta(minutes=15)) if phase == "running" else (
        timedelta(minutes=(interval or 10) + 5))
    stale = age > limit
    return {"phase": phase, "result": result,
            "stale": stale, "started_at": _safe_stamp(data.get("cycle_started_at"), now),
            "last_finished_at": _safe_stamp(data.get("last_finished_at"), now),
            "last_success_at": _safe_stamp(data.get("last_success_at"), now),
            "counts": {key: _count(_mapping(data.get("counts")).get(key)) for key in COUNTERS}}


def runtime_snapshot(now: datetime, runtime: Path | None = RUNTIME_DIR) -> dict:
    if runtime is None:
        return {"status": "unknown", "source": "not_connected", "updated_at": None, "services": [], "jobs": []}
    data = _read_record(runtime / "status.json")
    observed = _parse_stamp(data.get("updated_at"))
    age = _age(observed, now)
    phase = data.get("phase")
    if age is None or age >= timedelta(seconds=30):
        # Do not echo any process as alive if its supervisor record is stale.
        return {"status": "unknown", "source": "stale" if data else "missing",
                "updated_at": _safe_stamp(data.get("updated_at"), now), "services": [], "jobs": []}
    if phase not in ("running", "bootstrap", "stopped"):
        return {"status": "unknown", "source": "missing", "updated_at": _stamp(observed), "services": [], "jobs": []}
    services = []
    records = _mapping(data.get("services"))
    if phase == "running":
        for name in SERVICES:
            if name == "thumbnails" and name not in records:
                continue  # optional local service; remote VPS is not probed here
            raw = _mapping(records.get(name))
            running = raw.get("running")
            state = "ok" if running is True else "error" if running is False else "unknown"
            cycle = _cycle(runtime, name, raw, now) if running is True and name in ("stock", "images") else None
            if name in ("stock", "images") and state == "ok":
                if cycle is None or cycle["stale"] or cycle["result"] in (None, "partial", "error"):
                    state = "warning"
            services.append({"name": name, "status": state, "running": running if type(running) is bool else None,
                             "restarts": _count(raw.get("restarts")), "cycle": cycle})
    jobs = []
    if phase == "running":
        for name in JOBS:
            raw = _mapping(_mapping(data.get("jobs")).get(name))
            result = raw.get("last_result")
            stamp = _parse_stamp(raw.get("last_success"))
            hours = _count(raw.get("interval_hours"))
            age = _age(stamp, now)
            if result == "ERROR":
                state = "error"
            elif result == "OK" and age is not None and hours and age <= timedelta(hours=hours, minutes=15):
                state = "ok"
            else:
                state = "warning"
            jobs.append({"name": name, "status": state,
                         "running": raw.get("running") is True,
                         "last_success_at": _safe_stamp(raw.get("last_success"), now)})
    status = "error" if phase == "stopped" else "warning" if phase == "bootstrap" else (
        "warning" if any(r["status"] != "ok" for r in services + jobs) else "ok")
    return {"status": status, "source": phase, "updated_at": _stamp(observed),
            "services": services, "jobs": jobs}


def warehouse_summary(rows, now):
    by_code = {row.warehouse_code: row for row in rows}
    states = []
    for code in WAREHOUSE_CODES:
        row = by_code.get(code)
        stamp = row.last_completed_at if row else None
        age = _age(stamp, now)
        valid = row is not None and row.completed_runs > 0 and age is not None
        status = "unknown" if not valid else "ok" if age <= STOCK_FRESHNESS else "warning"
        states.append({"code": code, "name": WAREHOUSE_NAMES[code], "status": status,
                       "last_completed_at": _stamp(stamp) if valid else None,
                       "item_count": row.last_item_count if valid else None})
    return states


async def _database_snapshot(actor_id: int, now: datetime) -> dict:
    async with async_session_factory() as session:
        # Keep the entire operational picture read-only and bounded.
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        await session.execute(text("SET LOCAL statement_timeout = '4000ms'"))
        versions = (await session.execute(text("SELECT version_num FROM alembic_version"))).scalars().all()
        warehouse_rows = (await session.scalars(select(WarehouseStockSyncState))).all()
        counts = dict.fromkeys(NOTIFY_STATES, 0)
        n = StockNotification
        for state, total in (await session.execute(select(n.status, func.count()).group_by(n.status))).all():
            if state in counts:
                counts[state] = total
        overdue = await session.scalar(select(func.count()).select_from(n).where(or_(
            and_(n.status.in_(("pending", "failed")), n.next_attempt_at <= now - timedelta(minutes=30)),
            and_(n.status == "sending", n.locked_until <= now),
        )))
        sent = await session.scalar(select(func.max(n.sent_at)).where(n.status == "sent"))
        catalog = await classification_summary(session, actor_id)
        seen = await session.scalar(select(func.max(ClassificationProduct.last_seen_at))
                                    .where(ClassificationProduct.in_catalog.is_(True)))
        registrations = await session.scalar(select(func.count()).select_from(Client)
                                             .where(Client.registration_status == "awaiting_verification"))
        requests = await session.scalar(select(func.count()).select_from(SupplyRequest)
                                        .where(SupplyRequest.status.in_(("new", "reviewing", "planned", "ordered"))))
        return {"database": {"status": "ok", "revisions": [v for v in versions
                    if isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", v)]},
                "warehouses": warehouse_summary(warehouse_rows, now),
                "notifications": {"counts": counts, "overdue": overdue, "last_sent_at": _stamp(sent),
                                  "status": "warning" if overdue or counts["failed"] else "ok"},
                "catalog": {**catalog, "last_seen_at": _stamp(seen)},
                "work": {"registrations": registrations, "supply_requests": requests}}


async def system_snapshot(actor_id: int, *, local: bool, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    runtime = await asyncio.to_thread(runtime_snapshot, now, RUNTIME_DIR if local else None)
    try:
        data = await asyncio.wait_for(_database_snapshot(actor_id, now), timeout=6)
    except Exception as exc:
        # Only the exception class is logged; raw SQL, DSN and data are never returned.
        logger.warning("Состояние системы: база/диагностика недоступна (%s)", type(exc).__name__)
        data = {"database": {"status": "error", "revisions": []}, "warehouses": [],
                "notifications": None, "catalog": None, "work": None}
    return {"checked_at": _stamp(now), "runtime": runtime, **data}
