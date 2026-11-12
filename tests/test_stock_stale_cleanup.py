"""Регрессия: товары, исчезнувшие из полного отчёта, не остаются доступными.

Только имитации сессии: никаких запросов в PostgreSQL / МойСклад / Telegram.
"""
import os
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_PORT", "55432")
os.environ.setdefault("DB_NAME", "moyskladopt_bot_test_db")
os.environ.setdefault("DB_USER", "bot_user")
os.environ.setdefault("DB_PASSWORD", "not-a-real-password")

from app.integrations.moysklad.stock import StockRow
from app.integrations.moysklad.stock_warehouse import WarehouseQuantity
from app.models.stock import StockSyncState
from app.services.stock_sync_service import sync_stock_snapshot
from app.services.stock_warehouse_sync_service import sync_warehouse_snapshot

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


def product(uid, count=5):
    return StockRow(uid, f"Товар {uid[:4]}", Decimal(count), Decimal(0))


def old(uid, code=None, stock=5, reserve=0, seen="old timestamp"):
    values = {"moysklad_id": uid, "stock": Decimal(stock),
              "reserve": Decimal(reserve), "free_on_hand": max(Decimal(stock)-Decimal(reserve), Decimal(0)),
              "last_seen_at": seen}
    if code is not None:
        values["warehouse_code"] = code
    return SimpleNamespace(**values)


def fake_global_session(state, previous):
    session = Mock()
    session.get = AsyncMock(return_value=state)
    session.scalars = AsyncMock(return_value=SimpleNamespace(all=lambda: previous))
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    return session


def fake_warehouse_session(previous, states=None):
    if states is None:
        states = [SimpleNamespace(warehouse_code=code, completed_runs=2, last_item_count=3)
                  for code in ("main", "sample")]
    session = Mock()
    session.scalars = AsyncMock(side_effect=[SimpleNamespace(all=lambda: previous),
                                             SimpleNamespace(all=lambda: states)])
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    return session


class GlobalMissingCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_shows_missing_but_does_not_update(self):
        a = old(A, stock=550)
        b = old(B, stock=3)
        session = fake_global_session(StockSyncState(id=1, completed_runs=3, last_item_count=2), [a, b])
        summary = await sync_stock_snapshot(session, [product(B, 3)], apply=False)
        self.assertEqual((summary.missing_from_report, summary.stale_zeroed), (1, 1))
        self.assertEqual(a.free_on_hand, Decimal(550))
        self.assertEqual(summary.events, [])
        session.flush.assert_not_awaited()

    async def test_apply_zeros_missing_and_keeps_last_seen_at(self):
        a = old(A, stock=550)
        b = old(B, stock=3)
        session = fake_global_session(StockSyncState(id=1, completed_runs=3, last_item_count=2), [a, b])
        summary = await sync_stock_snapshot(session, [product(B, 3)], apply=True)
        self.assertEqual((a.stock, a.reserve, a.free_on_hand), (0, 0, 0))
        self.assertEqual(a.last_seen_at, "old timestamp")
        self.assertEqual(summary.events, [])
        self.assertEqual(summary.stale_zeroed, 1)
        session.flush.assert_awaited_once()

    async def test_disappearance_twice_generates_no_events(self):
        a = old(A, stock=0)
        b = old(B, stock=3)
        session = fake_global_session(StockSyncState(id=1, completed_runs=4, last_item_count=1), [a, b])
        summary = await sync_stock_snapshot(session, [product(B, 3)], apply=True)
        self.assertEqual(summary.events, [])
        self.assertEqual(summary.stale_zeroed, 0)
        self.assertEqual(a.free_on_hand, 0)

    async def test_return_from_zero_produces_event(self):
        a = old(A, stock=0)
        b = old(B, stock=3)
        session = fake_global_session(StockSyncState(id=1, completed_runs=4, last_item_count=1), [a, b])
        summary = await sync_stock_snapshot(session, [product(A, 4), product(B, 3)], apply=False)
        self.assertEqual(len(summary.events), 1)
        self.assertEqual(summary.events[0].kind, "became_available")
        self.assertEqual(summary.events[0].moysklad_id, A)

    async def test_massive_disappearance_is_rejected_before_updates(self):
        olds = [old(f"{i:08x}-1111-4111-8111-111111111111", stock=1) for i in range(100)]
        session = fake_global_session(StockSyncState(id=1, completed_runs=2, last_item_count=100), olds)
        with self.assertRaisesRegex(ValueError, "Массовое обнуление запрещено"):
            await sync_stock_snapshot(session, [product(olds[0].moysklad_id)], apply=True)
        session.execute.assert_awaited_once()  # advisory lock, no writes yet
        session.flush.assert_not_awaited()
        self.assertEqual(olds[1].free_on_hand, Decimal(1))


class WarehouseMissingCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_apply_missing_from_global_catalog_zeroes_both_warehouses(self):
        missing_main = old(A, "main", stock=550)
        missing_sample = old(A, "sample", stock=0)
        present_main = old(B, "main", stock=12)
        present_sample = old(B, "sample", stock=1)
        session = fake_warehouse_session([missing_main, missing_sample, present_main, present_sample])
        quantities = [WarehouseQuantity(B, "main", Decimal(12), Decimal(0)),
                      WarehouseQuantity(B, "sample", Decimal(1), Decimal(0))]
        summary = await sync_warehouse_snapshot(session, [product(B, 13)], quantities, apply=True)
        self.assertEqual(summary.missing_from_catalog, {"main": 1, "sample": 1})
        self.assertEqual(summary.stale_zeroed, {"main": 1, "sample": 0})
        self.assertEqual(missing_main.free_on_hand, 0)
        self.assertEqual(missing_main.last_seen_at, "old timestamp")
        self.assertEqual(present_main.free_on_hand, 12)
        self.assertEqual(summary.events, [])

    async def test_preview_does_not_change_missing_row(self):
        stale = old(A, "main", stock=2)
        session = fake_warehouse_session([stale])
        summary = await sync_warehouse_snapshot(session, [product(B)], [], apply=False)
        self.assertEqual(summary.stale_zeroed["main"], 1)
        self.assertEqual(stale.free_on_hand, Decimal(2))
        session.flush.assert_not_awaited()

    async def test_missing_from_by_store_on_known_product_becomes_zero(self):
        main = old(B, "main", stock=9)
        session = fake_warehouse_session([main])
        await sync_warehouse_snapshot(session, [product(B)], [], apply=True)
        self.assertEqual(main.free_on_hand, 0)
        self.assertEqual(main.stock, 0)

    async def test_reappearing_warehouse_item_is_notified_once(self):
        main = old(A, "main", stock=0)
        session = fake_warehouse_session([main])
        result = await sync_warehouse_snapshot(session, [product(A, 4)],
            [WarehouseQuantity(A, "main", Decimal(4), Decimal(0))], apply=False)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].kind, "became_available")
        self.assertEqual(result.events[0].warehouse_code, "main")


if __name__ == "__main__":
    unittest.main()
