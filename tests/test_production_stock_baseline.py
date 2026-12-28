"""D5.2: no real HTTP, database connections or external credentials."""
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
import io
import os
import sys
from types import SimpleNamespace
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import production_stock as stock
from app.core.warehouse_identity import EXPECTED_STORE_NAMES, WAREHOUSE_IDS
from app.production_moysklad import MoyskladCheckError
from app.services import production_stock_baseline as db

ITEM = "00000000-0000-4000-8000-000000000001"
ITEM2 = "00000000-0000-4000-8000-000000000002"
OTHER = "00000000-0000-4000-8000-000000000003"
TOKEN = "fixture-only-not-a-real-api-token"
ENV = {stock.MODE: stock.PERMIT, "ECZ_PRODUCTION_MODE": "runtime"}


def aggregate(id_=ITEM, stock_value=5, reserve=1):
    return {"id": id_, "name": "Private fixture product", "stock": stock_value, "reserve": reserve}


def reference(kind, id_):
    return {"href": f"https://example.invalid{stock.ROOT}/entity/{kind}/{id_}", "type": kind}


def part(store_id, stock_value, reserve=0):
    return {"meta": reference("store", store_id), "stock": stock_value, "reserve": reserve}


def bystore(id_=ITEM, parts=None):
    if parts is None:
        parts = [part(WAREHOUSE_IDS["main"], 4, 1), part(WAREHOUSE_IDS["sample"], 1)]
    return {"meta": reference("product", id_), "stockByStore": parts}


class ReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.read_item = AsyncMock()

    async def test_complete_match(self):
        snap = await stock.reconcile([aggregate()], [bystore()], self.read_item)
        self.assertEqual(len(snap.products), 1)
        self.assertEqual([q.free_on_hand for q in snap.quantities], [Decimal(3), Decimal(1)])
        self.assertEqual(snap.products[0].free_on_hand, Decimal(4))
        self.read_item.assert_not_awaited()

    async def test_other_warehouse_in_total_but_not_persisted(self):
        row = bystore(parts=[part(WAREHOUSE_IDS["main"], 4, 1),
                             part(WAREHOUSE_IDS["sample"], 1), part(OTHER, 2)])
        snap = await stock.reconcile([aggregate(stock_value=7)], [row], self.read_item)
        self.assertEqual(len(snap.quantities), 2)
        self.assertEqual(snap.products[0].stock, Decimal(7))

    async def test_zero_aggregate_only_is_allowed(self):
        snap = await stock.reconcile([aggregate(), aggregate(ITEM2, 0, 0)], [bystore()], self.read_item)
        self.assertEqual(snap.aggregate_only_zero, 1)
        self.assertEqual(len(snap.products), 2)

    async def test_nonzero_aggregate_only_refused(self):
        for physical, reserved in [(1, 0), (0, 1), (-1, 0)]:
            with self.subTest(physical=physical, reserved=reserved):
                with self.assertRaisesRegex(stock.BaselineError, "нет складской строки"):
                    await stock.reconcile([aggregate(), aggregate(ITEM2, physical, reserved)],
                                          [bystore()], self.read_item)

    async def test_mismatch_refused(self):
        with self.assertRaisesRegex(stock.BaselineError, "разные суммы stock/reserve=1"):
            await stock.reconcile([aggregate(stock_value=6)], [bystore()], self.read_item)

    async def test_reserve_mismatch_refused(self):
        with self.assertRaisesRegex(stock.BaselineError, "разные суммы"):
            await stock.reconcile([aggregate(reserve=0)], [bystore()], self.read_item)

    async def test_zero_total_extra_confirmed_by_card(self):
        self.read_item.return_value = {"id": ITEM2, "name": "Confirmed", "archived": False}
        extra = bystore(ITEM2, [part(WAREHOUSE_IDS["main"], 2), part(OTHER, -2)])
        snap = await stock.reconcile([aggregate()], [bystore(), extra], self.read_item)
        self.assertEqual(snap.reconciled, 1)
        self.assertEqual(snap.products[-1].stock, Decimal(0))
        self.assertEqual(snap.quantities[-1].stock, Decimal(2))
        self.read_item.assert_awaited_once_with("product", ITEM2)

    async def test_extra_nonzero_is_refused_before_lookup(self):
        extra = bystore(ITEM2, [part(WAREHOUSE_IDS["main"], 1)])
        with self.assertRaisesRegex(stock.BaselineError, "нулевой суммы"):
            await stock.reconcile([aggregate()], [bystore(), extra], self.read_item)
        self.read_item.assert_not_awaited()

    async def test_extra_archived_is_refused(self):
        self.read_item.return_value = {"id": ITEM2, "name": "Archived", "archived": True}
        extra = bystore(ITEM2, [part(WAREHOUSE_IDS["main"], 2), part(OTHER, -2)])
        with self.assertRaisesRegex(stock.BaselineError, "действующий"):
            await stock.reconcile([aggregate()], [bystore(), extra], self.read_item)

    async def test_missing_warehouse_refused(self):
        row = bystore(parts=[part(WAREHOUSE_IDS["main"], 5, 1)])
        with self.assertRaisesRegex(stock.BaselineError, "одного из двух"):
            await stock.reconcile([aggregate()], [row], self.read_item)

    async def test_duplicate_store_refused(self):
        row = bystore(parts=[part(WAREHOUSE_IDS["main"], 4, 1),
                             part(WAREHOUSE_IDS["main"], 1)])
        with self.assertRaisesRegex(stock.BaselineError, "Дублирование склада"):
            await stock.reconcile([aggregate()], [row], self.read_item)

    async def test_duplicate_product_refused(self):
        with self.assertRaisesRegex(stock.BaselineError, "Дублирование товара"):
            await stock.reconcile([aggregate()], [bystore(), bystore()], self.read_item)


class PageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.overrides = {}

    def handle(self, request):
        self.requests.append(request)
        path = request.url.path
        offset = int(request.url.params.get("offset", "0"))
        if (path, offset) in self.overrides:
            return self.overrides[(path, offset)]
        for code, store_id in WAREHOUSE_IDS.items():
            if path.endswith("/entity/store/" + store_id):
                return httpx.Response(200, json={"id": store_id, "name": EXPECTED_STORE_NAMES[code], "archived": False})
        rows = [aggregate(), aggregate(ITEM2, 0, 0)] if path.endswith("/all") else [bystore()]
        limit = int(request.url.params["limit"])
        return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows[offset:offset+limit]})

    async def load(self):
        async with httpx.AsyncClient(base_url=stock.API, transport=httpx.MockTransport(self.handle),
                                     trust_env=False, follow_redirects=False) as client:
            with patch.object(stock, "PAGE_SIZE", 1):
                return await stock.fetch_snapshot(client)

    async def test_pages_all_get_correct_offsets(self):
        snap = await self.load()
        self.assertEqual(len(snap.products), 2)
        self.assertEqual(len(self.requests), 5)
        self.assertTrue(all(r.method == "GET" and r.url.host == "api.moysklad.ru" for r in self.requests))
        self.assertEqual([r.url.params.get("offset") for r in self.requests], [None, None, "0", "1", "0"])

    async def test_size_changed_refused(self):
        self.overrides[(stock.ROOT + "/report/stock/all", 1)] = httpx.Response(
            200, json={"meta": {"size": 3}, "rows": [aggregate(ITEM2, 0, 0)]})
        with self.assertRaisesRegex(stock.BaselineError, "размер изменился"):
            await self.load()

    async def test_duplicate_across_pages_refused(self):
        self.overrides[(stock.ROOT + "/report/stock/all", 1)] = httpx.Response(
            200, json={"meta": {"size": 2}, "rows": [aggregate()]})
        with self.assertRaisesRegex(stock.BaselineError, "повтор UUID"):
            await self.load()

    async def test_missing_page_refused(self):
        self.overrides[(stock.ROOT + "/report/stock/all", 1)] = httpx.Response(
            200, json={"meta": {"size": 2}, "rows": []})
        with self.assertRaisesRegex(stock.BaselineError, "неполная страница"):
            await self.load()

    async def test_http_failure_refused_without_body(self):
        self.overrides[(stock.ROOT + "/report/stock/all", 1)] = httpx.Response(429, text=TOKEN)
        with self.assertRaisesRegex(MoyskladCheckError, "HTTP 429") as result:
            await self.load()
        self.assertNotIn(TOKEN, str(result.exception))

    async def test_missing_meta_size_refused(self):
        self.overrides[(stock.ROOT + "/report/stock/all", 0)] = httpx.Response(
            200, json={"meta": {}, "rows": [aggregate()]})
        with self.assertRaisesRegex(stock.BaselineError, "размер отчёта"):
            await self.load()


class ExternalReserveTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.rows = {
            ("all", "stock"): [],
            ("all", "reserve"): [{"assortmentId": ITEM2, "reserve": 144000}],
            ("bystore", "stock"): [],
            ("bystore", "reserve"): [{"assortmentId": ITEM2, "storeId": OTHER, "reserve": 144000}],
        }
        self.product = stock.Product(ITEM2, "Fixture reserve-only product", Decimal(0), Decimal(144000))

    def handle(self, request):
        self.requests.append(request)
        report = request.url.path.split("/")[-2]
        kind = request.url.params["stockType"]
        payload = self.rows[(report, kind)]
        return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

    async def confirm(self):
        async with httpx.AsyncClient(base_url=stock.API, transport=httpx.MockTransport(self.handle),
                                     trust_env=False, follow_redirects=False) as client:
            return await stock.confirm_external_reserve(client, self.product)

    async def test_observed_external_reserve_confirmed_with_four_filtered_gets(self):
        self.assertTrue(await self.confirm())
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(
            [(r.url.path.split("/")[-2], r.url.params["stockType"]) for r in self.requests],
            [("all", "stock"), ("all", "reserve"), ("bystore", "stock"), ("bystore", "reserve")],
        )
        for request in self.requests:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["filter"], f"assortmentId={ITEM2}")
            self.assertEqual(request.url.host, "api.moysklad.ru")

    async def test_explicit_zero_stock_and_zero_selected_reserve_are_allowed(self):
        self.rows[("all", "stock")] = [{"assortmentId": ITEM2, "stock": 0}]
        self.rows[("bystore", "stock")] = [{"assortmentId": ITEM2, "storeId": WAREHOUSE_IDS["main"], "stock": 0}]
        self.rows[("bystore", "reserve")].append(
            {"assortmentId": ITEM2, "storeId": WAREHOUSE_IDS["sample"], "reserve": 0})
        self.assertTrue(await self.confirm())

    async def test_physical_cancelling_balances_rejected(self):
        self.rows[("bystore", "stock")] = [
            {"assortmentId": ITEM2, "storeId": WAREHOUSE_IDS["main"], "stock": 5},
            {"assortmentId": ITEM2, "storeId": OTHER, "stock": -5},
        ]
        with self.assertRaisesRegex(stock.BaselineError, "нулевой физический"):
            await self.confirm()

    async def test_nonzero_compact_aggregate_stock_rejected(self):
        self.rows[("all", "stock")] = [{"assortmentId": ITEM2, "stock": 1}]
        with self.assertRaisesRegex(stock.BaselineError, "нулевой физический"):
            await self.confirm()

    async def test_changed_aggregate_reserve_rejected(self):
        self.rows[("all", "reserve")][0]["reserve"] = 143999
        with self.assertRaisesRegex(stock.BaselineError, "Изменился общий резерв"):
            await self.confirm()

    async def test_incomplete_warehouse_reserve_rejected(self):
        self.rows[("bystore", "reserve")][0]["reserve"] = 143999
        with self.assertRaisesRegex(stock.BaselineError, "Сумма резервов"):
            await self.confirm()

    async def test_selected_warehouse_reserve_rejected(self):
        for code in ("main", "sample"):
            with self.subTest(code=code):
                self.rows[("bystore", "reserve")][0]["storeId"] = WAREHOUSE_IDS[code]
                with self.assertRaisesRegex(stock.BaselineError, "выбранном складе"):
                    await self.confirm()

    async def test_negative_reserve_cannot_cancel_other_reserve(self):
        self.rows[("bystore", "reserve")] = [
            {"assortmentId": ITEM2, "storeId": OTHER, "reserve": 144001},
            {"assortmentId": ITEM2, "storeId": WAREHOUSE_IDS["main"], "reserve": -1},
        ]
        with self.assertRaisesRegex(stock.BaselineError, "Сумма резервов"):
            await self.confirm()

    async def test_unallocated_reserve_rejected(self):
        self.rows[("bystore", "reserve")][0].pop("storeId")
        with self.assertRaises(MoyskladCheckError):
            await self.confirm()

    async def test_duplicate_store_rejected(self):
        self.rows[("bystore", "reserve")] *= 2
        with self.assertRaisesRegex(stock.BaselineError, "повтор строки"):
            await self.confirm()

    async def test_other_product_in_response_not_ignored(self):
        self.rows[("all", "reserve")].append({"assortmentId": ITEM, "reserve": 0})
        with self.assertRaisesRegex(stock.BaselineError, "посторонняя"):
            await self.confirm()

    async def test_missing_value_rejected(self):
        self.rows[("all", "reserve")][0].pop("reserve")
        with self.assertRaisesRegex(stock.BaselineError, "неполная строка"):
            await self.confirm()

    async def test_compact_api_failure_aborts(self):
        self.rows[("bystore", "reserve")] = httpx.Response(429, text=TOKEN)
        with self.assertRaisesRegex(MoyskladCheckError, "HTTP 429") as result:
            await self.confirm()
        self.assertNotIn(TOKEN, str(result.exception))

    async def test_missing_nonzero_physical_or_negative_reserve_not_probed(self):
        check = AsyncMock(return_value=True)
        for physical, reserved in ((1, 0), (-1, 1), (0, -1), (1, 1)):
            with self.subTest(physical=physical, reserved=reserved):
                with self.assertRaisesRegex(stock.BaselineError, "нет складской строки"):
                    await stock.reconcile([aggregate(), aggregate(ITEM2, physical, reserved)],
                                          [bystore()], AsyncMock(), check)
        check.assert_not_awaited()

    async def test_unrelated_matched_mismatch_still_rejected_before_probe(self):
        check = AsyncMock(return_value=True)
        with self.assertRaisesRegex(stock.BaselineError, "разные суммы stock/reserve=1"):
            await stock.reconcile([aggregate(stock_value=8), aggregate(ITEM2, 0, 144000)],
                                  [bystore()], AsyncMock(), check)
        check.assert_not_awaited()

    async def test_unbounded_candidates_refused_before_probe(self):
        check = AsyncMock(return_value=True)
        with patch.object(stock, "MAX_RESERVE_ONLY", 1):
            with self.assertRaisesRegex(stock.BaselineError, "нет складской строки"):
                await stock.reconcile([aggregate(), aggregate(ITEM2, 0, 144000), aggregate(OTHER, 0, 1)],
                                      [bystore()], AsyncMock(), check)
        check.assert_not_awaited()

    async def test_unconfirmed_callback_rejected(self):
        with self.assertRaisesRegex(stock.BaselineError, "не подтверждён"):
            await stock.reconcile([aggregate(), aggregate(ITEM2, 0, 144000)],
                                  [bystore()], AsyncMock(), AsyncMock(return_value=False))

    async def test_full_fetch_retains_two_reserves_without_attributing_them_to_ecz(self):
        reserves = {ITEM2: 144000, "00000000-0000-4000-8000-000000000004": 97200}
        zero_id = "00000000-0000-4000-8000-000000000005"
        requests = []

        def handler(request):
            requests.append(request)
            path = request.url.path
            for code, store_id in WAREHOUSE_IDS.items():
                if path.endswith("/entity/store/" + store_id):
                    return httpx.Response(200, json={
                        "id": store_id, "name": EXPECTED_STORE_NAMES[code], "archived": False,
                    })
            if path.endswith("/current"):
                id_ = request.url.params["filter"].split("=")[1]
                kind = request.url.params["stockType"]
                if kind == "stock":
                    return httpx.Response(200, json=[])
                value = {"assortmentId": id_, "reserve": reserves[id_]}
                if "/bystore/" in path:
                    value["storeId"] = OTHER
                return httpx.Response(200, json=[value])
            rows = ([aggregate(), *(aggregate(id_, 0, value) for id_, value in reserves.items()),
                     aggregate(zero_id, 0, 0)] if path.endswith("/all") else [bystore()])
            offset = int(request.url.params["offset"])
            limit = int(request.url.params["limit"])
            return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows[offset:offset+limit]})

        async with httpx.AsyncClient(base_url=stock.API, transport=httpx.MockTransport(handler),
                                     trust_env=False, follow_redirects=False) as client:
            with patch.object(stock, "PAGE_SIZE", 2), redirect_stdout(io.StringIO()) as log:
                snapshot = await stock.fetch_snapshot(client)
                stock.describe(snapshot)

        self.assertEqual(snapshot.aggregate_only_zero, 1)
        self.assertEqual(snapshot.aggregate_only_external_reserve, 2)
        self.assertEqual(len(snapshot.products), 4)
        for product in snapshot.products:
            if product.moysklad_id in reserves:
                self.assertEqual(product.stock, Decimal(0))
                self.assertEqual(product.reserve, Decimal(reserves[product.moysklad_id]))
                self.assertEqual(product.free_on_hand, Decimal(0))
        self.assertEqual({q.moysklad_id for q in snapshot.quantities}, {ITEM})
        self.assertEqual(sum(r.url.path.endswith("/current") for r in requests), 8)
        self.assertTrue(all(r.method == "GET" for r in requests))
        self.assertIn("Общие остатки: 2/4", log.getvalue())
        self.assertIn("подтверждены только резервы вне двух складов: 2", log.getvalue())


class GuardTests(unittest.TestCase):
    def test_explicit_mode_and_apply_confirmation(self):
        real = ENV | {"MOYSKLAD_TOKEN": TOKEN}
        self.assertEqual(stock.validate_environment("preview", environ=real), TOKEN)
        self.assertEqual(stock.validate_environment("apply", stock.PERMIT, real), TOKEN)
        for confirmation in (None, "yes", "wrong"):
            with self.subTest(confirmation=confirmation), self.assertRaises(stock.BaselineError):
                stock.validate_environment("apply", confirmation, real)
        with self.assertRaises(stock.BaselineError):
            stock.validate_environment("preview", environ={"MOYSKLAD_TOKEN": TOKEN})

    def test_offline_actions_refuse_tokens(self):
        for action in ("check", "verify", "rehearse"):
            self.assertIsNone(stock.validate_environment(action, environ=ENV))
            with self.assertRaises(stock.BaselineError):
                stock.validate_environment(action, environ=ENV | {"MOYSKLAD_TOKEN": TOKEN})

    def test_unrelated_credentials_refused(self):
        for key in stock.FORBIDDEN:
            with self.subTest(key=key), self.assertRaises(stock.BaselineError):
                stock.validate_environment("check", environ=ENV | {key: TOKEN})

    def test_invalid_token_before_import_or_http(self):
        with patch.dict(os.environ, ENV, clear=True), patch.object(stock, "load_snapshot") as load, \
             redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(stock.main(["preview"]), 1)
        self.assertIn("токен", stderr.getvalue())
        load.assert_not_called()

    def test_precision_and_signed_stock(self):
        self.assertEqual(stock.decimal_value("-0.000001"), Decimal("-0.000001"))
        for value in ("0.0000001", "1e18", "NaN", True):
            with self.subTest(value=value), self.assertRaises((stock.BaselineError, MoyskladCheckError)):
                stock.decimal_value(value)

    def test_compose_is_one_shot(self):
        path = Path(__file__).resolve().parents[1] / "deploy/production/compose.stock-baseline.yml"
        code = path.read_text(encoding="utf-8")
        for required in ('profiles: ["stock-baseline"]', 'command: ["check"]', "read_only: true",
                         'BOT_TOKEN: ""', 'PRODUCT_THUMBNAIL_UPLOAD_TOKEN: ""',
                         '- backend', '- stock_baseline_egress', 'restart: "no"'):
            self.assertIn(required, code)
        for forbidden in ("ports:", "volumes:", "caddy_frontend", "ECZ_BOT_TOKEN"):
            self.assertNotIn(forbidden, code)



class DatabaseContractTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Exercise database inspection logic without installing/connecting PostgreSQL.
        # The real transaction is tested by the Docker rehearsal command (rollback).
        self.s = patch.dict(sys.modules, {"sqlalchemy": SimpleNamespace(text=lambda sql: sql)})
        self.s.start()
        self.addCleanup(self.s.stop)
        self.table_counts = {name: 0 for name in db.PROTECTED_EMPTY}
        self.table_counts.update(stock_items=2, stock_sync_state=1,
                                 stock_warehouse_items=4, stock_warehouse_sync_state=2)
        self.stamp = object()
        self.state = {"id": 1, "completed_runs": 1, "last_item_count": 2,
                      "last_completed_at": self.stamp}
        self.states = [{"warehouse_code": code, "completed_runs": 1, "last_item_count": 2,
                        "last_completed_at": self.stamp} for code in stock.CODES]
        self.group = {code: {"total": 2, "positive": 1, "invalid": 0}
                      for code in stock.CODES}
        self.connection = SimpleNamespace(scalar=AsyncMock(side_effect=self.scalar),
                                          execute=AsyncMock(side_effect=self.execute))

    def scalar(self, sql, params=None):
        if params:
            return 0
        return self.table_counts[sql.rsplit(".", 1)[-1]]

    def execute(self, sql, params=None):
        if "stock_warehouse_sync_state" in sql:
            value = self.states
        elif "stock_warehouse_items" in sql:
            value = self.group[params["code"]]
        else:
            value = self.state
        return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: value, all=lambda: value))

    async def test_written_values_match_exactly_including_zero_fill(self):
        snapshot = stock.synthetic_snapshot()
        product = snapshot.products[0]
        global_rows = [{"moysklad_id": product.moysklad_id, "name": product.name, "article": product.article,
                        "stock": product.stock, "reserve": product.reserve, "free_on_hand": product.free_on_hand}]
        warehouse_rows = [
            {"moysklad_id": product.moysklad_id, "warehouse_code": "main",
             "stock": Decimal(4), "reserve": Decimal(1), "free_on_hand": Decimal(3)},
            {"moysklad_id": product.moysklad_id, "warehouse_code": "sample",
             "stock": Decimal(0), "reserve": Decimal(0), "free_on_hand": Decimal(0)},
        ]
        def response(sql):
            return SimpleNamespace(mappings=lambda: SimpleNamespace(
                all=lambda: warehouse_rows if "warehouse_items" in sql else global_rows))
        conn = SimpleNamespace(execute=AsyncMock(side_effect=response))
        await db.verify_written_values(conn, snapshot.products, snapshot.quantities[:1])
        warehouse_rows[0]["stock"] = Decimal(9)
        with self.assertRaisesRegex(MoyskladCheckError, "складского снимка"):
            await db.verify_written_values(conn, snapshot.products, snapshot.quantities[:1])

    async def test_complete_receipt(self):
        result = await db.verify_snapshot(self.connection, expected_items=2)
        self.assertEqual(result["stock_items"], 2)
        self.assertEqual(result["warehouse_items"], 4)
        self.assertEqual(result["events"], 0)

    async def test_nonempty_protected_table_refuses_verify(self):
        self.table_counts["stock_notifications"] = 1
        with self.assertRaisesRegex(MoyskladCheckError, "stock_notifications"):
            await db.verify_snapshot(self.connection)

    async def test_second_apply_fails_empty_check(self):
        with self.assertRaisesRegex(MoyskladCheckError, "stock_items"):
            await db.require_empty_tables(self.connection, include_stock=True)

    async def test_wrong_warehouse_counts_refused(self):
        self.group["sample"]["total"] = 1
        with self.assertRaisesRegex(MoyskladCheckError, "количество"):
            await db.verify_snapshot(self.connection)

    async def test_invalid_free_quantity_refused(self):
        self.group["main"]["invalid"] = 1
        with self.assertRaisesRegex(MoyskladCheckError, "остатки"):
            await db.verify_snapshot(self.connection)

    async def test_state_cannot_be_subsequent_run(self):
        self.state["completed_runs"] = 2
        with self.assertRaisesRegex(MoyskladCheckError, "состояние"):
            await db.verify_snapshot(self.connection)


class OrchestrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = SimpleNamespace(dispose=AsyncMock())
        self.settings = SimpleNamespace()
        self.module_patch = patch.dict(sys.modules, {
            "app.core.config": SimpleNamespace(settings=self.settings),
            "app.db.database": SimpleNamespace(engine=self.engine),
        })
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)
        self.read = AsyncMock(return_value=None)
        self.write = AsyncMock(return_value={"events": 0})
        self.load = AsyncMock(return_value=stock.synthetic_snapshot())
        for obj, name, replacement in ((db, "read_status", self.read),
                                       (db, "write_initial", self.write),
                                       (stock, "load_snapshot", self.load)):
            p = patch.object(obj, name, replacement)
            p.start()
            self.addCleanup(p.stop)

    async def test_preview_reads_only(self):
        with patch.dict(os.environ, ENV | {"MOYSKLAD_TOKEN": TOKEN}, clear=True):
            await stock.run("preview")
        self.read.assert_awaited_once_with(self.engine, require_empty=True)
        self.load.assert_awaited_once_with(TOKEN)
        self.write.assert_not_awaited()
        self.engine.dispose.assert_awaited_once()

    async def test_rehearsal_always_rolls_back_no_api(self):
        with patch.dict(os.environ, ENV, clear=True):
            await stock.run("rehearse")
        self.load.assert_not_awaited()
        self.assertEqual(self.read.await_count, 2)
        self.assertTrue(self.write.await_args.kwargs["rollback"])
        self.assertEqual(self.write.await_args.args[1].products[0].name, "D5.2 synthetic rollback fixture")

    async def test_apply_requires_valid_complete_snapshot(self):
        self.load.side_effect = stock.BaselineError("fixture failure")
        with patch.dict(os.environ, ENV | {"MOYSKLAD_TOKEN": TOKEN}, clear=True):
            with self.assertRaises(stock.BaselineError):
                await stock.run("apply", stock.PERMIT)
        self.write.assert_not_awaited()
        self.engine.dispose.assert_awaited_once()

    async def test_apply_after_empty_check_and_successful_fetch(self):
        with patch.dict(os.environ, ENV | {"MOYSKLAD_TOKEN": TOKEN}, clear=True):
            await stock.run("apply", stock.PERMIT)
        self.read.assert_awaited_once_with(self.engine, require_empty=True)
        self.load.assert_awaited_once_with(TOKEN)
        self.assertFalse(self.write.await_args.kwargs["rollback"])

if __name__ == "__main__":
    unittest.main()
