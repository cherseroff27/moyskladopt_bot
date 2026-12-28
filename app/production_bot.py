"""Production bot preflight and separately armed polling.

The default check verifies Telegram identity/webhook and the production schema;
it does not receive updates, send messages, register commands or query MoySklad.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import logging
import os
import re
import sys

from app.core.production_bot_guard import _POLLING_PERMIT
from app.core.production_pilot import PILOT_ACTIVATION, PILOT_IDS_ENV, MAX_PILOT_IDS
from app.db.production_safety import (
    assert_runtime_connection, assert_runtime_url, ProductionSafetyError,
)

BOT_USERNAME = "ECZ_Phoenix_bot"
TOKEN_PATTERN = re.compile(r"([1-9][0-9]{0,18}):[A-Za-z0-9_-]{20,}")
ACTIVATION = "enable-public-polling"
POLLING_LOCK_ID = 202612280301
TELEGRAM_TIMEOUT = 15


class BotRuntimeError(RuntimeError):
    """Fixed diagnostic only; never reproduce tokens, webhook URLs or user data."""


def parse_ids(value, *, required):
    if not isinstance(value, str):
        raise BotRuntimeError("Неверный список Telegram ID сотрудников")
    if not value.strip() and not required:
        return frozenset()
    parts = [part.strip() for part in value.split(",")]
    if (not parts or any(not re.fullmatch(r"[1-9][0-9]{0,18}", part)
                         or int(part) >= 2**63 for part in parts)):
        raise BotRuntimeError("Укажите положительные числовые Telegram ID сотрудников")
    ids = frozenset(map(int, parts))
    if len(ids) != len(parts):
        raise BotRuntimeError("Telegram ID сотрудников не должны повторяться в одном списке")
    return ids


def validate_configuration(settings, *, live=False, pilot=False, environ=None):
    environ = os.environ if environ is None else environ
    # Disabled by default, even if a real token is installed on the host.
    if (live or pilot) and environ.get("ECZ_BOT_ACTIVATION") != (PILOT_ACTIVATION if pilot else ACTIVATION):
        raise BotRuntimeError("Публичный polling не разрешён; сначала пройдите приёмку")
    token = settings.bot_token or ""
    match = TOKEN_PATTERN.fullmatch(token)
    if not match or int(match.group(1)) >= 2**63:
        raise BotRuntimeError("Не задан корректный BOT_TOKEN рабочего бота")
    admins = parse_ids(settings.admin_telegram_ids, required=True)
    staff = parse_ids(settings.classification_staff_ids, required=False)
    if (live or pilot) and not (settings.moysklad_token or "").strip():
        raise BotRuntimeError("Для публичного запуска требуются настройки МойСклад")
    if not (live or pilot) and (settings.moysklad_token or settings.product_thumbnail_upload_token):
        raise BotRuntimeError("Для проверки Telegram не нужны секреты МойСклад и миниатюр")
    return int(match.group(1)), admins, staff


def validate_pilot_ids(admins, staff, environ=None):
    environ = os.environ if environ is None else environ
    ids = parse_ids(environ.get(PILOT_IDS_ENV, ""), required=True)
    if not 2 <= len(ids) <= MAX_PILOT_IDS or not (admins | staff) <= ids or not ids - (admins | staff):
        raise BotRuntimeError("Пилот: от 2 до 20 участников, включая всех сотрудников и хотя бы одного тестового клиента")
    return ids


def assert_pilot_clients(connection, ids):
    from sqlalchemy import text
    params = {f"id{i}": value for i, value in enumerate(sorted(ids))}
    keys = ", ".join(f":{key}" for key in params)
    if connection.execute(text(f"SELECT count(*) FROM public.clients WHERE telegram_id NOT IN ({keys})"), params).scalar_one():
        raise BotRuntimeError("В рабочей базе есть клиенты вне списка пилота; требуется отдельное решение")


async def verify_telegram(bot, expected_id):
    # Only non-mutating Bot API calls. Do not fetch updates or clear a webhook.
    me = await asyncio.wait_for(bot.get_me(), timeout=TELEGRAM_TIMEOUT)
    if (not me.is_bot or me.id != expected_id
            or (me.username or "").casefold() != BOT_USERNAME.casefold()):
        raise BotRuntimeError("Токен принадлежит не согласованному рабочему Telegram-боту")
    webhook = await asyncio.wait_for(bot.get_webhook_info(), timeout=TELEGRAM_TIMEOUT)
    if webhook.url:
        raise BotRuntimeError("У бота настроен webhook; автоматически удалять его запрещено")
    pending = webhook.pending_update_count
    if type(pending) is not int or pending < 0:
        raise BotRuntimeError("Telegram вернул некорректное состояние очереди")
    return pending


def assert_stock_ready(connection):
    """Refuse a launch against D2's empty or stale stock database."""
    from sqlalchemy import text
    assert_runtime_connection(connection)
    rows = connection.execute(text("""
        SELECT warehouse_code FROM public.stock_warehouse_sync_state
        WHERE warehouse_code IN ('main', 'sample')
          AND completed_runs > 0 AND last_item_count > 0
          AND last_completed_at BETWEEN now() - interval '30 minutes'
                                   AND now() + interval '5 minutes'
          AND EXISTS (
              SELECT 1 FROM public.stock_warehouse_items i
              WHERE i.warehouse_code = stock_warehouse_sync_state.warehouse_code
          )
    """)).scalars().all()
    if set(rows) != {"main", "sample"}:
        raise BotRuntimeError("Для публичного polling нужны свежие остатки обеих торговых точек")


@asynccontextmanager
async def polling_lock(engine, pilot_ids=None):
    """Hold one session-level advisory lock for the entire polling process."""
    from sqlalchemy import text
    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        try:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                await conn.run_sync(assert_stock_ready)
                if pilot_ids is not None:
                    await conn.run_sync(lambda c: assert_pilot_clients(c, pilot_ids))
                acquired = await conn.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": POLLING_LOCK_ID}
                )
                if acquired is not True:
                    raise BotRuntimeError("Рабочий polling уже запущен или удерживается блокировка")
        except BaseException:
            # Even if the server acquired the session lock just before a
            # cancellation/failed commit, the connection must not be pooled.
            await conn.invalidate()
            raise
        # No idle transaction while polling. Always explicitly release the lock,
        # including when the existing bot runner closes the shared engine pool.
        try:
            yield conn
        finally:
            try:
                async with conn.begin():
                    released = await conn.scalar(
                        text("SELECT pg_advisory_unlock(:key)"), {"key": POLLING_LOCK_ID}
                    )
                    if released is not True:
                        raise BotRuntimeError("Не удалось подтвердить освобождение блокировки")
            except BaseException:
                # A session-level advisory lock must not return to the pool.
                await conn.invalidate()
                raise


async def supervise_polling(connection, bot_main):
    """Stop polling when the session-level lock disappears (e.g. DB restart)."""
    from sqlalchemy import text

    async def monitor():
        while True:
            await asyncio.sleep(10)
            async with connection.begin():
                locked = await connection.scalar(text("""
                    SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory'
                    AND pid=pg_backend_pid() AND classid::bigint=:hi AND objid::bigint=:lo
                    AND objsubid=1 AND granted)
                """), {"hi": POLLING_LOCK_ID >> 32, "lo": POLLING_LOCK_ID & 0xffffffff})
            if locked is not True:
                raise BotRuntimeError("Блокировка polling потеряна")

    tasks = (asyncio.create_task(bot_main(production_permit=_POLLING_PERMIT, pilot_ids=None)),
             asyncio.create_task(monitor()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def run(*, live=False, pilot=False):
    if live and pilot:
        raise BotRuntimeError("Несовместимые режимы polling")
    if live and os.environ.get("ECZ_BOT_ACTIVATION") != ACTIVATION:
        raise BotRuntimeError("Публичный polling не разрешён; сначала пройдите приёмку")
    if live and os.environ.get("ECZ_BOT_ACCEPT_PENDING") != "accept":
        raise BotRuntimeError("Публичный запуск требует подтверждения обработки ожидающих updates")
    from app.core.config import settings
    from app.db.database import engine
    from run_production_application import check_database
    from aiogram import Bot

    assert_runtime_url(engine.url)
    bot_id, admins, staff = validate_configuration(settings, live=live, pilot=pilot)
    pilot_ids = validate_pilot_ids(admins, staff) if pilot else None
    # Schema/role must pass before any API call.
    await check_database(engine)
    try:
        if pilot:
            from app.production_launch_readiness import snapshot
            readiness = await snapshot(engine)
            if not readiness["ready"]:
                raise BotRuntimeError("Рабочая инфраструктура не прошла D7.1")
        async with Bot(settings.bot_token) as bot:
            pending = await verify_telegram(bot, bot_id)
        print(f"[BOT CHECK] Telegram: @{BOT_USERNAME}; токен и идентификатор подтверждены", flush=True)
        print(f"[BOT CHECK] Webhook отсутствует; ожидающих обновлений: {pending}", flush=True)
        print(f"[BOT CHECK] Администраторов: {len(admins)}; классификаторов: {len(staff)}", flush=True)
        if not (pilot or live):
            print("[BOT CHECK] OK: polling, отправка и МойСклад не запускались", flush=True)
            return
        if pending and os.environ.get("ECZ_BOT_ACCEPT_PENDING") != "accept":
            raise BotRuntimeError("Есть ожидающие обновления; требуется отдельное решение перед запуском")
        async with polling_lock(engine, pilot_ids) as connection:
            from app.main import main as bot_main
            if pilot:
                print(f"[BOT PILOT] Ограниченный polling: участников {len(pilot_ids)}; создание контрагентов отключено", flush=True)
            else:
                print("[BOT LIVE] Публичный polling; обработка ожидающих updates разрешена; рассылка отдельно", flush=True)
            if live:
                await supervise_polling(connection, bot_main)
            else:
                await bot_main(production_permit=_POLLING_PERMIT, pilot_ids=pilot_ids)
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check", "pilot", "live"])
    args = parser.parse_args(argv)
    # Avoid logging exception input values from HTTP/ORM clients in this CLI.
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(live=args.mode == "live", pilot=args.mode == "pilot"))
    except (ProductionSafetyError, BotRuntimeError) as error:
        print(f"[BOT CHECK] ОШИБКА: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"[BOT CHECK] ОШИБКА: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
