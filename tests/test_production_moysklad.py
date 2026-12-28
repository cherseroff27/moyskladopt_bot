"""D5.1 regression tests: every response is local and synthetic."""
import contextlib
import copy
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from app import production_moysklad as ms
from app.core.warehouse_identity import EXPECTED_STORE_NAMES, WAREHOUSE_IDS

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fixture-only-not-a-real-api-token"
PRIVATE = "private-fixture-do-not-print"
ITEM = "00000000-0000-4000-8000-000000000001"
ENV = {ms.MODE: ms.MODE_VALUE, "MOYSKLAD_TOKEN": TOKEN}


def fixture():
    prefix = ms.ROOT
    result = {
        f"{prefix}/entity/store/{value}": {
            "id": value, "name": EXPECTED_STORE_NAMES[code], "archived": False,
        }
        for code, value in WAREHOUSE_IDS.items()
    }
    meta = {"href": f"https://example.invalid/entity/product/{ITEM}", "type": "product"}
    row = {"id": ITEM, "name": PRIVATE, "meta": meta}
    result.update({
        f"{prefix}/entity/assortment": {"meta": {"size": 1}, "rows": [row]},
        f"{prefix}/report/stock/all": {"meta": {"size": 1}, "rows": [
            {"meta": meta, "stock": 35.5, "reserve": 2, "name": PRIVATE}
        ]},
        f"{prefix}/report/stock/bystore": {"meta": {"size": 1}, "rows": [
            {"meta": meta, "name": PRIVATE, "stockByStore": [
                {"meta": {"href": f"https://example.invalid/entity/store/{WAREHOUSE_IDS['main']}"},
                 "stock": "35.5", "reserve": 2}
            ]}
        ]},
    })
    return result


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payloads = fixture()
        self.requests = []
        self.lines = []
        self.override = {}

    def handler(self, request):
        self.requests.append(request)
        path = request.url.path
        if path in self.override:
            value = self.override[path]
            if isinstance(value, Exception):
                raise value
            return value
        return httpx.Response(200, json=self.payloads[path])

    async def probe(self):
        async with httpx.AsyncClient(
            base_url=ms.API, headers={"Authorization": f"Bearer {TOKEN}"},
            transport=httpx.MockTransport(self.handler), follow_redirects=False,
            trust_env=False,
        ) as client:
            await ms.probe(client, emit=self.lines.append)

    async def test_exact_five_gets_without_ref_follow_or_sensitive_output(self):
        await self.probe()
        self.assertEqual([r.url.path for r in self.requests], list(self.payloads))
        for r in self.requests:
            self.assertEqual((r.method, r.url.scheme, r.url.host), ("GET", "https", "api.moysklad.ru"))
            self.assertEqual(r.headers["Authorization"], f"Bearer {TOKEN}")
            self.assertEqual(r.content, b"")
        self.assertEqual(dict(self.requests[2].url.params), {
            "filter": "archived=true;archived=false", "groupBy": "variant", "limit": "5", "offset": "0",
        })
        self.assertEqual(dict(self.requests[3].url.params), {
            "stockMode": "all", "limit": "5", "offset": "0",
        })
        self.assertEqual(dict(self.requests[4].url.params), {
            "stockMode": "all", "groupBy": "variant", "limit": "5", "offset": "0",
        })
        log = "\n".join(self.lines)
        self.assertIn("OK:", self.lines[-1])
        for private in (PRIVATE, TOKEN, ITEM, "example.invalid"):
            self.assertNotIn(private, log)

    async def test_wrong_warehouse_name_aborts_at_first_request(self):
        first = next(iter(self.payloads))
        self.payloads[first]["name"] = PRIVATE
        with self.assertRaisesRegex(ms.MoyskladCheckError, "название") as result:
            await self.probe()
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn(PRIVATE, str(result.exception))

    async def test_archived_warehouse_aborts(self):
        first = next(iter(self.payloads))
        self.payloads[first]["archived"] = True
        with self.assertRaisesRegex(ms.MoyskladCheckError, "действующий"):
            await self.probe()
        self.assertEqual(len(self.requests), 1)

    async def test_wrong_warehouse_uuid_aborts(self):
        first = next(iter(self.payloads))
        self.payloads[first]["id"] = WAREHOUSE_IDS["sample"]
        with self.assertRaisesRegex(ms.MoyskladCheckError, "идентификатор"):
            await self.probe()
        self.assertEqual(len(self.requests), 1)

    async def test_http_errors_neither_retry_nor_log_body(self):
        first = next(iter(self.payloads))
        for status in (401, 403, 429, 503):
            with self.subTest(status=status):
                self.requests.clear()
                self.override[first] = httpx.Response(status, text=PRIVATE)
                with self.assertRaisesRegex(ms.MoyskladCheckError, f"HTTP {status}") as result:
                    await self.probe()
                self.assertEqual(len(self.requests), 1)
                self.assertNotIn(PRIVATE, str(result.exception))

    async def test_redirect_is_not_followed(self):
        first = next(iter(self.payloads))
        self.override[first] = httpx.Response(302, headers={"Location": "https://example.invalid/"})
        with self.assertRaisesRegex(ms.MoyskladCheckError, "HTTP 302"):
            await self.probe()
        self.assertEqual(len(self.requests), 1)

    async def test_transport_error_redacts_exception_message(self):
        first = next(iter(self.payloads))
        self.override[first] = httpx.ConnectError(PRIVATE)
        with self.assertRaisesRegex(ms.MoyskladCheckError, "ConnectError") as result:
            await self.probe()
        self.assertNotIn(PRIVATE, str(result.exception))

    async def test_invalid_json_rejected(self):
        first = next(iter(self.payloads))
        self.override[first] = httpx.Response(200, text=PRIVATE)
        with self.assertRaisesRegex(ms.MoyskladCheckError, "не JSON"):
            await self.probe()

    async def test_oversized_response_rejected(self):
        first = next(iter(self.payloads))
        self.override[first] = httpx.Response(200, content=b"x" * (ms.MAX_RESPONSE_BYTES + 1))
        with self.assertRaisesRegex(ms.MoyskladCheckError, "лимит размера"):
            await self.probe()

    async def test_missing_stock_reserve_aborts(self):
        self.payloads[f"{ms.ROOT}/report/stock/all"]["rows"][0].pop("reserve")
        with self.assertRaisesRegex(ms.MoyskladCheckError, "stock/reserve"):
            await self.probe()
        self.assertEqual(len(self.requests), 4)

    async def test_duplicate_stock_row_aborts(self):
        sample = self.payloads[f"{ms.ROOT}/report/stock/all"]
        sample["rows"].append(copy.deepcopy(sample["rows"][0]))
        sample["meta"]["size"] = 2
        with self.assertRaisesRegex(ms.MoyskladCheckError, "повтор товара"):
            await self.probe()

    async def test_bystore_structure_must_be_present(self):
        self.payloads[f"{ms.ROOT}/report/stock/bystore"]["rows"][0].pop("stockByStore")
        with self.assertRaisesRegex(ms.MoyskladCheckError, "stockByStore"):
            await self.probe()

    async def test_global_report_optional_meta_size(self):
        self.payloads[f"{ms.ROOT}/report/stock/all"].pop("meta")
        await self.probe()
        self.assertIn("meta.size: не указан", self.lines[-3])

    async def test_assortment_incomplete_page_aborts(self):
        self.payloads[f"{ms.ROOT}/entity/assortment"]["meta"]["size"] = 6
        with self.assertRaisesRegex(ms.MoyskladCheckError, "размер выборки"):
            await self.probe()
        self.assertEqual(len(self.requests), 3)

    async def test_run_configures_strict_http_client(self):
        original = httpx.AsyncClient
        client_calls = []

        def build(**kwargs):
            client_calls.append(kwargs)
            return original(**kwargs, transport=httpx.MockTransport(self.handler))

        with patch.dict(os.environ, ENV, clear=True), patch.object(httpx, "AsyncClient", side_effect=build), \
             contextlib.redirect_stdout(io.StringIO()):
            await ms.run()
        self.assertEqual(len(client_calls), 1)
        kwargs = client_calls[0]
        self.assertFalse(kwargs["trust_env"])
        self.assertFalse(kwargs["follow_redirects"])
        self.assertEqual(kwargs["base_url"], ms.API)
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(len(self.requests), 5)


class SafetyTests(unittest.TestCase):
    def test_environment_safe_and_injection_rejected(self):
        self.assertEqual(ms.validate_environment(ENV), TOKEN)
        for token in ("", "short", TOKEN + "\nBOT_TOKEN=bad", TOKEN + "$evil", TOKEN + " "):
            with self.subTest(token_length=len(token)):
                with self.assertRaises(ms.MoyskladCheckError):
                    ms.validate_environment({**ENV, "MOYSKLAD_TOKEN": token})

    def test_wrong_mode_and_unrelated_secrets_are_rejected(self):
        with self.assertRaises(ms.MoyskladCheckError):
            ms.validate_environment({"MOYSKLAD_TOKEN": TOKEN})
        for key in ms._FORBIDDEN:
            with self.subTest(key=key):
                with self.assertRaises(ms.MoyskladCheckError):
                    ms.validate_environment({**ENV, key: PRIVATE})

    def test_cli_missing_token_fails_before_client_created(self):
        with patch.dict(os.environ, {ms.MODE: ms.MODE_VALUE}, clear=True), \
             patch.object(httpx, "AsyncClient") as client, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(ms.main(["check"]), 1)
        client.assert_not_called()
        self.assertIn("Не задан корректный токен", err.getvalue())

    def test_secret_file_is_exclusive_and_permissions_restricted(self):
        spec = importlib.util.spec_from_file_location(
            "create_moysklad_env", ROOT / "deploy/production/create-moysklad-env.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / module.FILENAME
            with self.assertRaises(ms.MoyskladCheckError):
                module.write_env(path, "invalid")
            self.assertFalse(path.exists())
            module.write_env(path, TOKEN)
            self.assertEqual(path.read_text(encoding="ascii"), f"ECZ_MOYSKLAD_TOKEN={TOKEN}\n")
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                module.write_env(path, TOKEN + "-replacement")
            self.assertEqual(path.read_text(encoding="ascii"), f"ECZ_MOYSKLAD_TOKEN={TOKEN}\n")

    def test_compose_isolation_contract(self):
        # No PyYAML dependency in production requirements.
        text = (ROOT / "deploy/production/compose.moysklad.yml").read_text(encoding="utf-8")
        self.assertIn('profiles: ["moysklad-check"]', text)
        self.assertIn('networks:\n      - moysklad_egress', text)
        self.assertIn('read_only: true', text)
        self.assertIn('MOYSKLAD_TOKEN: ${ECZ_MOYSKLAD_TOKEN:-}', text)
        self.assertIn('entrypoint: ["python", "-m", "app.production_moysklad"]', text)
        for forbidden in ("- backend", "env_file:", "depends_on:", "DB_PASSWORD:", "ports:", "volumes:", "BOT_TOKEN:"):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()
