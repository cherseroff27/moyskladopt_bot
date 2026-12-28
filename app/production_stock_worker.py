"""D5.3: production-only stock refresh. No Telegram, queue preparation or sender."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import os
import signal
import sys
import time

from app import production_stock as source
from app.db.production_safety import ProductionSafetyError, assert_runtime_url
from app.production_moysklad import MoyskladCheckError, validate_token
from app.services import production_stock_baseline as baseline

MODE = "ECZ_STOCK_WORKER_MODE"
ACTIVATION = "ECZ_STOCK_WORKER_ACTIVATION"
PERMIT = "refresh-confirmed-stock"
CODES = source.CODES
ZERO = Decimal(0)
MAX_INTERVAL = 20  # Keep the existing 30-minute freshness threshold useful.
MIN_INTERVAL = 5
# Separate session-lock from the stock writers' transaction lock.
WORKER_LOCK = 20261228053
FORBIDDEN = source.FORBIDDEN + ("ECZ_WEB_ACTIVATION", "ECZ_BOT_ACTIVATION")


class WorkerError(RuntimeError):
    """Fixed diagnostics only."""


@dataclass(frozen=True)
class Generation:
    runs: int
    count: int
    stamp: datetime
    warehouses: tuple[datetime, ...]


def validate_environment(action, confirmation=None, interval=10, environ=None):
    environ = os.environ if environ is None else environ
    if environ.get("ECZ_PRODUCTION_MODE") != "runtime" or environ.get(MODE) != "stock-only":
        raise WorkerError("Требуется изолированное production-окружение stock-only")
    if any(environ.get(key) for key in FORBIDDEN):
        raise WorkerError("Секреты Telegram, кабинета и миниатюр запрещены")
    if type(interval) is not int or not MIN_INTERVAL <= interval <= MAX_INTERVAL:
        raise WorkerError("Интервал должен быть 5–20 минут")
    if action in ("once", "loop"):
        if confirmation != PERMIT or environ.get(ACTIVATION) != PERMIT:
            raise WorkerError("Запись требует активации worker и явного подтверждения")
    elif confirmation is not None:
        raise WorkerError("Подтверждение допустимо только для once/loop")
    if action in ("preview", "once", "loop"):
        return validate_token(environ.get("MOYSKLAD_TOKEN"))
    if environ.get("MOYSKLAD_TOKEN"):
        raise WorkerError("Для офлайн-проверки передайте пустой токен МойСклад")
    return None


def generation_from_rows(global_rows, warehouse_rows):
    if len(global_rows) != 1 or global_rows[0]["id"] != 1:
        raise WorkerError("Начальный общий снимок отсутствует или повреждён; требуется D5.2")
    state = global_rows[0]
    by_code = {row["warehouse_code"]: row for row in warehouse_rows}
    if set(by_code) != set(CODES) or len(warehouse_rows) != len(CODES):
        raise WorkerError("Начальные снимки двух складов не подтверждены")
    runs, count, stamp = state["completed_runs"], state["last_item_count"], state["last_completed_at"]
    now = datetime.now(timezone.utc)

    def valid_stamp(value):
        return isinstance(value, datetime) and value.tzinfo is not None and value <= now

    if runs < 1 or count < 1 or not valid_stamp(stamp):
        raise WorkerError("Начальный снимок не завершён")
    if any(row["completed_runs"] != runs or row["last_item_count"] != count
           or not valid_stamp(row["last_completed_at"]) for row in by_code.values()):
        raise WorkerError("Состояния двух складов расходятся с общим снимком")
    return Generation(runs, count, stamp, tuple(by_code[code]["last_completed_at"] for code in CODES))


async def generation(connection):
    from sqlalchemy import text
    g = (await connection.execute(text(
        "SELECT id, completed_runs, last_item_count, last_completed_at FROM public.stock_sync_state"
    ))).mappings().all()
    w = (await connection.execute(text(
        "SELECT warehouse_code, completed_runs, last_item_count, last_completed_at FROM public.stock_warehouse_sync_state"
    ))).mappings().all()
    return generation_from_rows(g, w)


def validate_values(state, general, warehouses, snapshot=None):
    """Current rows must equal the snapshot. Retained historical rows must be zero."""
    ids = set()
    fresh = {}
    actual = {}
    pairs = set()
    positive = dict.fromkeys(CODES, 0)
    for row in general:
        id_ = row["moysklad_id"]
        values = (row["stock"], row["reserve"], row["free_on_hand"])
        if id_ in ids or values[2] != max(ZERO, values[0] - values[1]):
            raise WorkerError("Некорректная строка общего снимка")
        ids.add(id_)
        if row["last_seen_at"] == state.stamp:
            fresh[id_] = (row["name"], row["article"], *values)
        elif row["last_seen_at"] > state.stamp or values != (ZERO, ZERO, ZERO):
            raise WorkerError("Устаревшая общая строка не обнулена")
    if len(fresh) != state.count:
        raise WorkerError("Число актуальных общих строк не совпадает с состоянием")
    fresh_pairs = set()
    stamps = dict(zip(CODES, state.warehouses))
    for row in warehouses:
        id_, code = row["moysklad_id"], row["warehouse_code"]
        key = (id_, code)
        values = (row["stock"], row["reserve"], row["free_on_hand"])
        if id_ not in ids or code not in stamps or key in pairs or values[2] != max(ZERO, values[0] - values[1]):
            raise WorkerError("Некорректная складская строка")
        pairs.add(key)
        if row["last_seen_at"] == stamps[code]:
            fresh_pairs.add(key)
            actual[key] = values
            positive[code] += int(values[2] > ZERO)
        elif row["last_seen_at"] > stamps[code] or values != (ZERO, ZERO, ZERO):
            raise WorkerError("Устаревшая складская строка не обнулена")
    if pairs != {(id_, code) for id_ in ids for code in CODES} or fresh_pairs != {
            (id_, code) for id_ in fresh for code in CODES}:
        raise WorkerError("Состав актуальных и исторических строк двух складов расходится")
    if snapshot is not None:
        expected = {p.moysklad_id: (p.name, p.article, p.stock, p.reserve, p.free_on_hand)
                    for p in snapshot.products}
        expected_warehouses = {(id_, code): (ZERO, ZERO, ZERO) for id_ in expected for code in CODES}
        for q in snapshot.quantities:
            expected_warehouses[(q.moysklad_id, q.warehouse_code)] = (q.stock, q.reserve, q.free_on_hand)
        if fresh != expected or actual != expected_warehouses:
            raise WorkerError("Записанные значения отличаются от проверенного API-снимка")
    return {"runs": state.runs, "current_items": state.count, "warehouse_items": state.count * len(CODES),
            "retained_items": len(ids) - state.count, "positive": positive}


async def verify_values(connection, state, snapshot=None):
    from sqlalchemy import text
    general = (await connection.execute(text(
        "SELECT moysklad_id, name, article, stock, reserve, free_on_hand, last_seen_at FROM public.stock_items"
    ))).mappings().all()
    warehouses = (await connection.execute(text(
        "SELECT moysklad_id, warehouse_code, stock, reserve, free_on_hand, last_seen_at FROM public.stock_warehouse_items"
    ))).mappings().all()
    return validate_values(state, general, warehouses, snapshot)


async def read_status(engine):
    from sqlalchemy import text
    assert_runtime_url(engine.url)
    async with engine.connect() as conn:
        async with conn.begin():
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            await conn.execute(text("SET LOCAL statement_timeout = '30s'"))
            await conn.run_sync(lambda c: baseline.check_schema(c, read_only=True))
            state = await generation(conn)
            return state, await verify_values(conn, state)


async def lock_transaction(conn):
    from sqlalchemy import text
    from app.services.stock_sync_service import LOCK_ID
    await conn.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE"))
    await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
    await conn.execute(text("SET LOCAL statement_timeout = '120s'"))
    await conn.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": LOCK_ID})
    await conn.run_sync(lambda c: baseline.check_schema(c, read_only=False))


async def persist(session, conn, snapshot, previous):
    if await generation(conn) != previous:
        raise WorkerError("Снимок обновлён другим процессом во время загрузки; запись отменена")
    if not 0 <= time.monotonic() - snapshot.fetched_at_monotonic <= baseline.MAX_SNAPSHOT_AGE:
        raise WorkerError("Снимок устарел до записи")
    from app.integrations.moysklad.stock import StockRow
    from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
    from app.services.stock_sync_service import sync_stock_snapshot
    from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot
    catalog = [StockRow(p.moysklad_id, p.name, p.stock, p.reserve, p.article) for p in snapshot.products]
    quantities = [WarehouseQuantity(q.moysklad_id, q.warehouse_code, q.stock, q.reserve) for q in snapshot.quantities]
    # Do NOT bypass the existing mass-disappearance guard. Neither service sends notifications.
    try:
        general = await sync_stock_snapshot(session, catalog, apply=True)
    except ValueError as exc:
        # Existing guard rejects abrupt mass disappearance; do not bypass it.
        raise WorkerError("Общий снимок отклонён проверкой остатков (в том числе массового исчезновения)") from exc
    warehouse = await sync_warehouse_snapshot(session, catalog, quantities, apply=True, record_restock_windows=True)
    await session.flush()
    state = await generation(conn)
    if general.first_snapshot or warehouse.first_warehouses or state.runs != previous.runs + 1:
        raise WorkerError("Повторная синхронизация не подтвердила продолжение начального снимка")
    result = await verify_values(conn, state, snapshot)
    return {**result, "global_events": len(general.events), "warehouse_events": len(warehouse.events)}


async def write_snapshot(engine, snapshot, previous):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    assert_runtime_url(engine.url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            conn = await session.connection()
            await lock_transaction(conn)
            receipt = await persist(session, conn, snapshot, previous)
        return receipt


async def rehearsal(engine):
    """One real transaction with two synthetic cycles on an empty rehearsal DB."""
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from app.integrations.moysklad.stock import StockRow
    from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
    from app.services.stock_sync_service import sync_stock_snapshot
    from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot
    assert_runtime_url(engine.url)
    await baseline.read_status(engine, require_empty=True)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    async with factory() as session:
        async with session.begin():
            conn = await session.connection()
            await lock_transaction(conn)
            await baseline.require_empty_tables(conn, include_stock=True)
            initial = source.synthetic_snapshot()
            p = initial.products[0]
            await sync_stock_snapshot(session, [StockRow(p.moysklad_id, p.name, p.stock, p.reserve, p.article)], apply=True)
            await sync_warehouse_snapshot(session, [StockRow(p.moysklad_id, p.name, p.stock, p.reserve, p.article)],
                [WarehouseQuantity(q.moysklad_id, q.warehouse_code, q.stock, q.reserve) for q in initial.quantities],
                apply=True)
            await session.flush()
            previous = await generation(conn)
            # Increase one warehouse, remove the other's balance; test the actual ORM.
            changed = replace(initial, products=(replace(p, stock=Decimal(7)),),
                quantities=(replace(initial.quantities[0], stock=Decimal(7)),),
                fetched_at_monotonic=time.monotonic())
            receipt = await persist(session, conn, changed, previous)
            if receipt["runs"] != 2 or receipt["positive"] != {"main": 1, "sample": 0}:
                raise WorkerError("Синтетический второй снимок не подтверждён")
            await session.rollback()
    await baseline.read_status(engine, require_empty=True)
    print(f"[STOCK WORKER] REHEARSE: {receipt}; обе записи и события отменены, БД пуста", flush=True)


async def cycle(engine, token, *, write, lock_check=None):
    previous, receipt = await read_status(engine)
    print(f"[STOCK WORKER] Последний снимок: {receipt}", flush=True)
    snapshot = await source.load_snapshot(token)
    source.describe(snapshot)
    if not write:
        print("[STOCK WORKER] OK: preview; запись не выполнялась", flush=True)
        return
    if lock_check is not None:
        await lock_check()
    receipt = await write_snapshot(engine, snapshot, previous)
    print(f"[STOCK WORKER] COMMIT: {receipt}; рассылка отключена", flush=True)


def next_delay(interval, elapsed, failures):
    # Retry a complete snapshot, never individual partial pages. Limit retry pressure.
    if failures:
        return min(interval * 60, 60 * 2 ** min(failures - 1, 4))
    return max(60, interval * 60 - elapsed)


def safe_error(exc):
    if isinstance(exc, (WorkerError, source.BaselineError, MoyskladCheckError, ProductionSafetyError)):
        return str(exc)
    return type(exc).__name__  # No SQL parameters, URLs or token-containing exception payloads.


async def run_loop(engine, token, interval, stop, lock_check):
    failures = 0
    while not stop.is_set():
        # If the session was lost, exit rather than keep working without its lock.
        await lock_check()
        start = time.monotonic()
        try:
            await cycle(engine, token, write=True, lock_check=lock_check)
            failures = 0
        except Exception as exc:
            failures += 1
            print(f"[STOCK WORKER] Ошибка цикла: {safe_error(exc)}; последний снимок сохраняется при отказе транзакции",
                  file=sys.stderr, flush=True)
        delay = next_delay(interval, time.monotonic() - start, failures)
        print(f"[STOCK WORKER] Следующий цикл через {delay:.0f} с", flush=True)
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass


async def run(action, confirmation=None, interval=10):
    token = validate_environment(action, confirmation, interval)
    from app.core.config import settings
    from app.db.database import engine
    try:
        if any(getattr(settings, key.lower(), None) for key in FORBIDDEN):
            raise WorkerError("В настройках обнаружены запрещённые секреты")
        if action == "check":
            _, receipt = await read_status(engine)
            print(f"[STOCK WORKER] CHECK: {receipt}; только чтение БД", flush=True)
        elif action == "rehearse":
            await rehearsal(engine)
        elif action == "preview":
            await cycle(engine, token, write=False)
        else:
            from sqlalchemy import text
            # Hold a database session lock across network fetches and all loop cycles,
            # without keeping an open transaction during sleep. Never start a second worker.
            assert_runtime_url(engine.url)
            await read_status(engine)
            async with engine.connect() as lock_conn:
                pid = await lock_conn.scalar(text("SELECT pg_backend_pid()"))
                locked = await lock_conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK})
                await lock_conn.commit()
                if not locked:
                    raise WorkerError("Другой production stock worker уже запущен")
                async def lock_check():
                    actual_pid = await lock_conn.scalar(text("SELECT pg_backend_pid()"))
                    await lock_conn.commit()
                    if actual_pid != pid:
                        raise WorkerError("Сессия блокировки worker потеряна; требуется перезапуск")

                try:
                    await lock_check()
                    if action == "once":
                        await cycle(engine, token, write=True, lock_check=lock_check)
                    else:
                        stop = asyncio.Event()
                        loop = asyncio.get_running_loop()
                        # A SIGTERM allows the current bounded cycle to finish; no new cycle.
                        try:
                            loop.add_signal_handler(signal.SIGTERM, stop.set)
                        except (NotImplementedError, RuntimeError):
                            pass
                        await run_loop(engine, token, interval, stop, lock_check)
                finally:
                    try:
                        await lock_conn.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK})
                        await lock_conn.commit()
                    finally:
                        # If unlock/commit fails, never return a potentially locked session to the pool.
                        await lock_conn.invalidate()
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "rehearse", "preview", "once", "loop"))
    parser.add_argument("--confirm")
    parser.add_argument("--interval-minutes", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        asyncio.run(run(args.action, args.confirm, args.interval_minutes))
    except KeyboardInterrupt:
        print("[STOCK WORKER] Остановлен", flush=True)
    except Exception as exc:
        print(f"[STOCK WORKER] ОШИБКА: {safe_error(exc)}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
