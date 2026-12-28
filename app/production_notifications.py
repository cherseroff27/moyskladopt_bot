"""D7.3: isolated post-cutover notification delivery, disabled by default."""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import re
import signal
import sys

from app.db.production_safety import assert_runtime_url
from app.production_bot import TOKEN_PATTERN, assert_stock_ready, parse_ids, verify_telegram

ACTIVATION = "send-new-stock-notifications"
LOCK_ID = 202612280302
INTERVAL = 60
MAX_PER_CYCLE = 5


class NotificationError(RuntimeError):
    """Fixed diagnostic only."""


@dataclass(frozen=True)
class Boundary:
    event_id: int
    not_before: datetime
    mode: str
    ids: frozenset[int]

    def recipients(self, active):
        active = frozenset(active)
        return active & self.ids if self.mode == "canary" else active - self.ids


def validate(action, confirm=None, environ=None):
    e = os.environ if environ is None else environ
    if e.get("ECZ_PRODUCTION_MODE") != "runtime":
        raise NotificationError("Требуется production runtime")
    if any(e.get(k) for k in ("MOYSKLAD_TOKEN", "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "ECZ_BOT_ACTIVATION")):
        raise NotificationError("Лишние секреты или активация polling")
    if action == "check":
        if e.get("BOT_TOKEN") or e.get("ECZ_NOTIFY_ACTIVATION") not in (None, "", "disabled"):
            raise NotificationError("Для read-only проверки токен и активация запрещены")
        return None
    if e.get("ECZ_NOTIFY_ACTIVATION") != ACTIVATION or (action == "once" and confirm != ACTIVATION):
        raise NotificationError("Рассылка требует отдельной активации и подтверждения")
    mode = e.get("ECZ_NOTIFY_MODE")
    if mode not in ("canary", "public"):
        raise NotificationError("Требуется явно выбрать canary или public")
    raw = e.get("ECZ_NOTIFY_START_AFTER_ID", "")
    if not re.fullmatch(r"[0-9]{1,19}", raw) or int(raw) >= 2**63:
        raise NotificationError("Требуется подтверждённый ID границы событий")
    stamp = e.get("ECZ_NOTIFY_NOT_BEFORE", "")
    try:
        # Only UTC, not an ambiguous local timestamp.
        if not stamp.endswith("+00:00"):
            raise ValueError
        ts = datetime.fromisoformat(stamp)
        if ts.utcoffset() != timedelta(0) or ts > datetime.now(timezone.utc):
            raise ValueError
    except ValueError:
        raise NotificationError("Требуется подтверждённая дата UTC границы событий") from None
    try:
        ids = parse_ids(e.get("ECZ_NOTIFY_IDS", ""), required=mode == "canary")
    except RuntimeError:
        raise NotificationError("Некорректный список Telegram ID рассылки") from None
    if mode == "canary" and len(ids) > 5:
        raise NotificationError("Canary: не более пяти согласованных получателей")
    return Boundary(int(raw), ts, mode, ids)


async def database_report(engine):
    from sqlalchemy import text
    from run_production_application import check_schema

    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            await conn.run_sync(check_schema)
            row = (await conn.execute(text("""
                SELECT (SELECT coalesce(max(id), 0) FROM public.stock_warehouse_events) AS watermark,
                       clock_timestamp() AS cutoff,
                       (SELECT count(*) FROM public.clients WHERE registration_status='active') AS active,
                       (SELECT count(*) FROM public.stock_notifications
                        WHERE status IN ('pending','sending','failed')) AS open
            """))).mappings().one()
            return dict(row, cutoff=row["cutoff"].astimezone(timezone.utc).isoformat())


@asynccontextmanager
async def sender_lock(engine):
    from sqlalchemy import text
    async with engine.connect() as conn:
        try:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.run_sync(assert_stock_ready)
                if await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": LOCK_ID}) is not True:
                    raise NotificationError("Другой отправитель уже работает")
            async def verify_lock():
                async with conn.begin():
                    if await conn.scalar(text("""
                        SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory'
                        AND pid=pg_backend_pid() AND classid::bigint=:hi AND objid::bigint=:lo
                        AND objsubid=1 AND granted)
                    """), {"hi": LOCK_ID >> 32, "lo": LOCK_ID & 0xffffffff}) is not True:
                        raise NotificationError("Блокировка отправителя потеряна")
            yield verify_lock
        finally:
            # Closing the physical connection also releases a session-level
            # advisory lock after cancellation, rather than returning it to pool.
            await conn.invalidate()


async def cycle(factory, bot, boundary, policy, verify_lock, *, app_url=None, app_url_ios=None, stop=None):
    from sqlalchemy import text
    from app.services.stock_notification_service import enqueue_new_availability, deliver_one, EVENT_TTL_HOURS
    from app.services.personal_stock_service import enqueue_personal
    from app.services.low_stock_notification_service import enqueue_low_stock

    await verify_lock()
    now = datetime.now(timezone.utc)
    cutoff = max(now - timedelta(hours=EVENT_TTL_HOURS), boundary.not_before)
    params = dict(now=now, cutoff=cutoff, min_event_id=boundary.event_id)
    async with factory.begin() as session:
        conn = await session.connection()
        await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
        await conn.run_sync(assert_stock_ready)
        active = (await session.scalars(text("SELECT telegram_id FROM public.clients WHERE registration_status='active'"))).all()
        allowed = boundary.recipients(active)
        if not allowed:
            return {"recipients": 0, "queued": 0, "delivery": {}}
        created = await enqueue_new_availability(
            session, now=now, min_event_id=boundary.event_id, allowed_ids=allowed,
            not_before=boundary.not_before,
        )
        personal = await enqueue_personal(session, allowed, **params)
        low = await enqueue_low_stock(session, policy, allowed, **params)
    counts = Counter()
    for _ in range(MAX_PER_CYCLE):
        if stop is not None and stop.is_set():
            break
        await verify_lock()
        result = await deliver_one(bot, factory, allowed, min_event_id=boundary.event_id,
                                   production_cutoff=(boundary.event_id, boundary.not_before),
                                   low_stock_policy=policy, app_url=app_url, app_url_ios=app_url_ios)
        if result is None:
            break
        counts[result] += 1
        # A retry-after is persisted by the delivery service; stop this batch.
        if result == "failed":
            break
    return {"recipients": len(allowed), "queued": created + personal + low, "delivery": dict(counts)}


async def run(action, confirm=None):
    boundary = validate(action, confirm)
    from app.core.config import settings
    from app.db.database import engine, async_session_factory
    from app.services.low_stock_policy import LowStockPolicy
    from aiogram import Bot

    try:
        report = await database_report(engine)
        if action == "check":
            print("[NOTIFY CHECK] " + json.dumps(report, sort_keys=True), flush=True)
            print("[NOTIFY CHECK] OK: only read-only DB; no outbox or Telegram", flush=True)
            return
        if boundary.event_id > report["watermark"]:
            raise NotificationError("Граница событий впереди рабочей БД")
        # No possibility of silently replaying historical queued work on a
        # first deployment: older work is not claimed or changed.
        match = TOKEN_PATTERN.fullmatch(settings.bot_token or "")
        if not match or int(match.group(1)) >= 2**63:
            raise NotificationError("Некорректный токен рабочего бота")
        policy = LowStockPolicy(settings.low_stock_drop_percent, settings.low_stock_limit,
                                {k.strip().casefold(): v for k, v in settings.low_stock_limits_by_unit.items()},
                                settings.low_stock_cooldown_hours)
        async with sender_lock(engine) as verify_lock:
            async with Bot(settings.bot_token) as bot:
                await verify_telegram(bot, int(match.group(1)))
                print(f"[NOTIFY] mode={boundary.mode}; start_after={boundary.event_id}; not_before={boundary.not_before.isoformat()}", flush=True)
                stop = asyncio.Event()
                loop = asyncio.get_running_loop()
                if action == "live":
                    for sig in (signal.SIGTERM, signal.SIGINT):
                        loop.add_signal_handler(sig, stop.set)
                while not stop.is_set():
                    result = await cycle(async_session_factory, bot, boundary, policy, verify_lock,
                                         app_url=settings.ecz_app_url_android, app_url_ios=settings.ecz_app_url_ios, stop=stop)
                    print("[NOTIFY] CYCLE " + json.dumps(result, sort_keys=True), flush=True)
                    if action == "once":
                        break
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=INTERVAL)
                    except TimeoutError:
                        pass
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "once", "live"))
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(args.action, args.confirm))
    except NotificationError as exc:
        print(f"[NOTIFY] ОШИБКА: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[NOTIFY] ОШИБКА: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
