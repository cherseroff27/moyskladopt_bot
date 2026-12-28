"""Production units: synthetic inputs, no database or real network."""
from contextlib import redirect_stdout, redirect_stderr
import io
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import production_stock_units as u

A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
TOKEN = "fixture-token-not-a-real-secret"
PATH = f"{u.ROOT}/entity/product"


def env(**kwargs):
    return {"ECZ_PRODUCTION_MODE": "runtime", u.MODE: "units-only", **kwargs}


class UnitBoundaryTests(unittest.TestCase):
    def test_check_without_token(self):
        self.assertIsNone(u.validate_environment("check", environ=env()))
        self.assertIsNone(u.validate_environment("rehearse", environ=env()))
        with self.assertRaises(u.UnitsError):
            u.validate_environment("check", environ=env(MOYSKLAD_TOKEN=TOKEN))

    def test_writes_double_confirmation(self):
        for action in ("once", "loop"):
            with self.subTest(action=action):
                with self.assertRaises(u.UnitsError):
                    u.validate_environment(action, u.PERMIT, environ=env(MOYSKLAD_TOKEN=TOKEN))
                with self.assertRaises(u.UnitsError):
                    u.validate_environment(action, environ=env(MOYSKLAD_TOKEN=TOKEN, **{u.ACTIVATION: u.PERMIT}))
                self.assertEqual(u.validate_environment(action, u.PERMIT,
                    environ=env(MOYSKLAD_TOKEN=TOKEN, **{u.ACTIVATION: u.PERMIT})), TOKEN)

    def test_forbidden_values_and_interval(self):
        for key in u.FORBIDDEN:
            with self.assertRaises(u.UnitsError):
                u.validate_environment("check", environ=env(**{key: "fixture"}))
        for interval in (0, 25, True):
            with self.assertRaises(u.UnitsError):
                u.validate_environment("check", interval=interval, environ=env())
        with self.assertRaises(u.UnitsError):
            u.validate_environment("check", environ={})

    def test_preview_activation_not_needed(self):
        self.assertEqual(u.validate_environment("preview", environ=env(MOYSKLAD_TOKEN=TOKEN)), TOKEN)

    def test_preserve_missing_update_only_matches(self):
        expected, report = u.plan({A, B, C}, {A: "кг", B: "шт"}, {A: "л", C: "упак", D: "шт"})
        self.assertEqual(expected, {A: "л", B: "шт", C: "упак"})
        self.assertEqual(report, {"total": 3, "before": 2, "matched": 2, "new": 1,
                                  "changed": 1, "retained": 1, "with_unit": 3,
                                  "without_unit": 0, "outside_stock": 1})

    def test_unknown_not_filled(self):
        expected, report = u.plan({A, B}, {}, {A: "кг"})
        self.assertEqual(expected, {A: "кг"})
        self.assertEqual(report["without_unit"], 1)

    def test_empty_and_malformed_rejected(self):
        for labels in ({}, {B: "шт"}, {A: ""}, {A: "x" * 61}, {A: " кг "}, {A: "кг\x00"}):
            with self.subTest(labels=labels), self.assertRaises(u.UnitsError):
                u.plan({A}, {}, labels)
        with self.assertRaises(u.UnitsError):
            u.plan({A}, {B: "шт"}, {A: "кг"})

    def test_error_does_not_echo_exception_payload(self):
        self.assertEqual(u.safe_error(ValueError("sensitive fixture")), "ValueError")


class UnitPagesTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_get_only_pages(self):
        calls = []
        def handler(request):
            calls.append((request.method, request.url.path, dict(request.url.params)))
            offset = int(request.url.params["offset"])
            rows = [{"id": x} for x in (A, B, C)][offset:offset+2]
            return httpx.Response(200, json={"meta": {"size": 3}, "rows": rows})
        async with httpx.AsyncClient(base_url="https://example.invalid",
                                     transport=httpx.MockTransport(handler)) as client:
            with patch.object(u, "PAGE_SIZE", 2), redirect_stdout(io.StringIO()):
                result = await u.pages(client, PATH)
        self.assertEqual([x["id"] for x in result], [A, B, C])
        self.assertEqual(calls, [
            ("GET", PATH, {"limit": "2", "offset": "0"}),
            ("GET", PATH, {"limit": "2", "offset": "2"}),
        ])

    async def test_empty_collections_allowed(self):
        with patch.object(u, "get_json", new_callable=AsyncMock,
                          return_value={"meta": {"size": 0}, "rows": []}), redirect_stdout(io.StringIO()):
            self.assertEqual(await u.pages(None, f"{u.ROOT}/entity/variant"), [])

    async def test_bad_pages_block_write(self):
        valid = {"meta": {"size": 2}, "rows": [{"id": A}]}
        examples = [
            [valid, {"meta": {"size": 2}, "rows": [{"id": A}]}],
            [valid, {"meta": {"size": 3}, "rows": [{"id": B}]}],
            [{"meta": {"size": 2}, "rows": []}],
            [{"meta": {"size": True}, "rows": []}],
            [{"meta": {"size": 1}, "rows": [{"id": "bad-id"}]}],
        ]
        for sequence in examples:
            with self.subTest(sequence=sequence), patch.object(u, "PAGE_SIZE", 1), patch.object(
                    u, "get_json", new_callable=AsyncMock, side_effect=sequence), redirect_stdout(io.StringIO()):
                with self.assertRaises((u.UnitsError, u.MoyskladCheckError)):
                    await u.pages(None, PATH)

    async def test_no_arbitrary_endpoint(self):
        with patch.object(u, "get_json", new_callable=AsyncMock) as get:
            with self.assertRaises(u.UnitsError):
                await u.pages(None, "/api/remap/1.2/entity/counterparty")
            get.assert_not_awaited()

    async def test_preview_never_calls_write(self):
        from types import SimpleNamespace
        scan = SimpleNamespace(labels={A: "кг"}, scanned=1, uoms=1)
        with patch.object(u, "read_status", new_callable=AsyncMock, return_value={}), patch.object(
                u, "load_scan", new_callable=AsyncMock, return_value=scan), patch.object(
                u, "write_scan", new_callable=AsyncMock) as write, redirect_stdout(io.StringIO()):
            await u.cycle(None, TOKEN, write=False)
        write.assert_not_awaited()

    async def test_failed_fetch_never_calls_write(self):
        with patch.object(u, "read_status", new_callable=AsyncMock, return_value={}), patch.object(
                u, "load_scan", new_callable=AsyncMock, side_effect=u.UnitsError("bad scan")), patch.object(
                u, "write_scan", new_callable=AsyncMock) as write, redirect_stdout(io.StringIO()):
            with self.assertRaises(u.UnitsError):
                await u.cycle(None, TOKEN, write=True, pid=1)
        write.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
