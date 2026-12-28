"""D5.3 fixture tests: never access a real network or database."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import asyncio
import io
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

from app import production_stock as source
from app import production_stock_worker as worker
from app.production_moysklad import MoyskladCheckError

ENV = {"ECZ_PRODUCTION_MODE": "runtime", worker.MODE: "stock-only"}
TOKEN = "fixture-only-not-a-real-token"
LIVE = ENV | {worker.ACTIVATION: worker.PERMIT, "MOYSKLAD_TOKEN": TOKEN}


class Guards(unittest.TestCase):
    def test_check_and_rehearse_offline(self):
        for action in ("check", "rehearse"):
            self.assertIsNone(worker.validate_environment(action, environ=ENV))
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, environ=LIVE)

    def test_requires_runtime_and_worker_mode(self):
        for env in ({}, ENV | {"ECZ_PRODUCTION_MODE": "bootstrap"}, ENV | {worker.MODE: "other"}):
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment("check", environ=env)

    def test_preview_requires_real_shape_not_activation(self):
        self.assertEqual(worker.validate_environment("preview", environ=ENV | {"MOYSKLAD_TOKEN": TOKEN}), TOKEN)
        with self.assertRaises(MoyskladCheckError):
            worker.validate_environment("preview", environ=ENV)

    def test_write_needs_both_gates(self):
        for action in ("once", "loop"):
            self.assertEqual(worker.validate_environment(action, worker.PERMIT, environ=LIVE), TOKEN)
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, worker.PERMIT, environ=LIVE | {worker.ACTIVATION: "disabled"})
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment(action, environ=LIVE)

    def test_no_telegram_or_admin_secrets(self):
        for key in worker.FORBIDDEN:
            with self.subTest(key=key), self.assertRaises(worker.WorkerError):
                worker.validate_environment("once", worker.PERMIT, environ=LIVE | {key: TOKEN})

    def test_interval_bounds_and_redundant_confirmation(self):
        for interval in (4, 21, True, 5.5):
            with self.assertRaises(worker.WorkerError):
                worker.validate_environment("check", interval=interval, environ=ENV)
        with self.assertRaises(worker.WorkerError):
            worker.validate_environment("preview", worker.PERMIT, environ=LIVE)

    def test_retry_delay_and_reset(self):
        self.assertEqual([worker.next_delay(10, 0, i) for i in range(1, 7)], [60, 120, 240, 480, 600, 600])
        self.assertEqual(worker.next_delay(10, 100, 0), 500)
        self.assertEqual(worker.next_delay(10, 700, 0), 60)
        self.assertEqual(worker.next_delay(5, 0, 9), 300)

    def test_unexpected_error_is_redacted(self):
        self.assertEqual(worker.safe_error(ValueError(TOKEN)), "ValueError")
        self.assertEqual(worker.safe_error(source.BaselineError("safe fixed diagnostic")), "safe fixed diagnostic")

    def test_isolated_compose_contract(self):
        code = (Path(__file__).resolve().parents[1] / "deploy/production/compose.stock-worker.yml").read_text()
        for value in ('profiles: ["stock-worker"]', 'BOT_TOKEN: ""', 'PRODUCT_THUMBNAIL_UPLOAD_TOKEN: ""',
                      "read_only: true", "restart: unless-stopped", "stop_grace_period: 7m",
                      "app.production_stock_worker", "refresh-confirmed-stock", "stock_worker_egress"):
            self.assertIn(value, code)
        for value in ("ports:", "volumes:", "caddy_frontend", "ECZ_BOT_TOKEN"):
            self.assertNotIn(value, code)


class DataVerification(unittest.TestCase):
    def setUp(self):
        self.stamp = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.earlier = self.stamp - timedelta(minutes=10)
        self.global_state = {"id": 1, "completed_runs": 2, "last_item_count": 1, "last_completed_at": self.stamp}
        self.warehouse_states = [{"warehouse_code": code, "completed_runs": 2, "last_item_count": 1,
                                  "last_completed_at": self.stamp} for code in worker.CODES]
        self.snapshot = source.synthetic_snapshot()
        p = self.snapshot.products[0]
        self.id = p.moysklad_id
        self.general = [{"moysklad_id": self.id, "name": p.name, "article": p.article,
                         "stock": p.stock, "reserve": p.reserve, "free_on_hand": p.free_on_hand,
                         "last_seen_at": self.stamp}]
        self.warehouses = [{"moysklad_id": q.moysklad_id, "warehouse_code": q.warehouse_code,
                            "stock": q.stock, "reserve": q.reserve, "free_on_hand": q.free_on_hand,
                            "last_seen_at": self.stamp} for q in self.snapshot.quantities]

    def generation(self):
        return worker.generation_from_rows([self.global_state], self.warehouse_states)

    def historical(self):
        self.general.append(dict(self.general[0], moysklad_id="old", stock=Decimal(0), reserve=Decimal(0),
                                 free_on_hand=Decimal(0), last_seen_at=self.earlier))
        self.warehouses.extend(dict(q, moysklad_id="old", stock=Decimal(0), reserve=Decimal(0),
                                    free_on_hand=Decimal(0), last_seen_at=self.earlier)
                               for q in self.warehouses[:2])

    def test_verified_fresh_and_retained_historical(self):
        self.historical()
        result = worker.validate_values(self.generation(), self.general, self.warehouses, self.snapshot)
        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["current_items"], 1)
        self.assertEqual(result["retained_items"], 1)
        self.assertEqual(result["positive"], {"main": 1, "sample": 1})

    def test_requires_initial_generation(self):
        with self.assertRaises(worker.WorkerError):
            worker.generation_from_rows([], self.warehouse_states)
        self.global_state["completed_runs"] = 0
        with self.assertRaises(worker.WorkerError):
            self.generation()

    def test_mismatched_store_generation(self):
        self.warehouse_states[0]["completed_runs"] = 1
        with self.assertRaises(worker.WorkerError):
            self.generation()

    def test_invalid_timestamp(self):
        self.global_state["last_completed_at"] = self.stamp + timedelta(days=1)
        with self.assertRaises(worker.WorkerError):
            self.generation()

    def test_missing_warehouse_state(self):
        self.warehouse_states.pop()
        with self.assertRaises(worker.WorkerError):
            self.generation()

    def test_missing_current_warehouse_row(self):
        self.warehouses.pop()
        with self.assertRaises(worker.WorkerError):
            worker.validate_values(self.generation(), self.general, self.warehouses)

    def test_nonzero_historical_row(self):
        self.historical()
        self.warehouses[-1].update(stock=Decimal(9), free_on_hand=Decimal(9))
        with self.assertRaisesRegex(worker.WorkerError, "Устаревшая"):
            worker.validate_values(self.generation(), self.general, self.warehouses)

    def test_nonzero_historical_global(self):
        self.historical()
        self.general[-1].update(stock=Decimal(9), free_on_hand=Decimal(9))
        with self.assertRaisesRegex(worker.WorkerError, "Устаревшая"):
            worker.validate_values(self.generation(), self.general, self.warehouses)

    def test_mismatch_exact_values_even_if_free_correct(self):
        self.warehouses[0].update(stock=Decimal(5), reserve=Decimal(2))
        with self.assertRaisesRegex(worker.WorkerError, "отличаются"):
            worker.validate_values(self.generation(), self.general, self.warehouses, self.snapshot)

    def test_free_on_hand_mismatch(self):
        self.general[0]["free_on_hand"] = Decimal(99)
        with self.assertRaises(worker.WorkerError):
            worker.validate_values(self.generation(), self.general, self.warehouses)

    def test_current_row_count_mismatch(self):
        self.general[0]["last_seen_at"] = self.earlier
        self.general[0].update(stock=Decimal(0), reserve=Decimal(0), free_on_hand=Decimal(0))
        with self.assertRaises(worker.WorkerError):
            worker.validate_values(self.generation(), self.general, self.warehouses)


class Orchestration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.snapshot = source.synthetic_snapshot()
        self.read = AsyncMock(return_value=("generation", {"runs": 1}))
        self.load = AsyncMock(return_value=self.snapshot)
        self.write = AsyncMock(return_value={"runs": 2})
        for module, name, mock in ((worker, "read_status", self.read), (source, "load_snapshot", self.load),
                                   (worker, "write_snapshot", self.write)):
            p = patch.object(module, name, mock)
            p.start()
            self.addCleanup(p.stop)

    async def test_changed_generation_blocks_before_orm(self):
        with patch.object(worker, "generation", AsyncMock(return_value="changed")):
            with self.assertRaisesRegex(worker.WorkerError, "другим процессом"):
                await worker.persist(None, None, self.snapshot, "generation")

    async def test_stale_snapshot_blocks_before_orm(self):
        with patch.object(worker, "generation", AsyncMock(return_value="generation")):
            with self.assertRaisesRegex(worker.WorkerError, "устарел"):
                await worker.persist(None, None, replace(self.snapshot, fetched_at_monotonic=-1), "generation")

    async def test_preview_no_write(self):
        with redirect_stdout(io.StringIO()):
            await worker.cycle("engine", TOKEN, write=False)
        self.write.assert_not_awaited()

    async def test_complete_cycle_writes_once(self):
        lock = AsyncMock()
        with redirect_stdout(io.StringIO()):
            await worker.cycle("engine", TOKEN, write=True, lock_check=lock)
        self.write.assert_awaited_once_with("engine", self.snapshot, "generation")
        lock.assert_awaited_once()

    async def test_network_failure_never_writes(self):
        self.load.side_effect = MoyskladCheckError("fixture failure")
        with redirect_stdout(io.StringIO()), self.assertRaises(MoyskladCheckError):
            await worker.cycle("engine", TOKEN, write=True)
        self.write.assert_not_awaited()

    async def test_invalid_state_prevents_api(self):
        self.read.side_effect = worker.WorkerError("no baseline")
        with self.assertRaises(worker.WorkerError):
            await worker.cycle("engine", TOKEN, write=True)
        self.load.assert_not_awaited()
        self.write.assert_not_awaited()

    async def test_lost_lock_after_fetch_never_writes(self):
        lock = AsyncMock(side_effect=worker.WorkerError("lock lost"))
        with redirect_stdout(io.StringIO()), self.assertRaises(worker.WorkerError):
            await worker.cycle("engine", TOKEN, write=True, lock_check=lock)
        self.write.assert_not_awaited()

    async def test_loop_exits_if_session_lock_lost_before_cycle(self):
        lock = AsyncMock(side_effect=worker.WorkerError("lock lost"))
        with self.assertRaises(worker.WorkerError):
            await worker.run_loop("engine", TOKEN, 10, asyncio.Event(), lock)
        self.load.assert_not_awaited()

    async def test_stop_after_failure_prevents_next_cycle(self):
        stop = asyncio.Event()
        async def fail(*args, **kwargs):
            stop.set()
            raise MoyskladCheckError("fixture failure")
        with patch.object(worker, "cycle", side_effect=fail) as cycle, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            await worker.run_loop("engine", TOKEN, 10, stop, AsyncMock())
        cycle.assert_awaited_once()

if __name__ == "__main__":
    unittest.main()
