"""Operational read-only dashboard: sources, freshness, privacy and HTTP boundaries."""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import make_mocked_request

from app.core import runtime_status as telemetry
from app.db.database import engine
from app.services import system_status_service as status
from app.web.classification_app import build_app
from app.web.classification_auth import Sessions
from tests.db_safety import assert_test_database, database_test

NOW = datetime(2026, 12, 27, 18, 30, tzinfo=timezone.utc)
ACTOR = 7001


class StatusSourceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def snapshot(self):
        return status.runtime_snapshot(NOW, self.root)

    def supervisor(self, **kw):
        raw = {
            "updated_at": NOW.isoformat(), "phase": "running",
            "services": {"bot": {"pid": 42, "running": True, "restarts": 1, "secret": "not public"},
                         "stock": {"pid": 43, "running": True, "started_at": (NOW - timedelta(minutes=5)).isoformat()},
                         "images": {"pid": 44, "running": False, "restarts": 2},
                         "web": {"pid": 45, "running": True}},
            "jobs": {"catalog": {"last_success": NOW.isoformat(), "last_result": "OK", "interval_hours": 6},
                     "backup": {"last_result": "ERROR", "running": True}},
            "log": "SECRET", "token": "ABC",
        }
        raw.update(kw)
        self.write("status.json", raw)

    def test_missing_stale_and_future_supervisor_never_claim_process_alive(self):
        self.assertEqual(self.snapshot()["source"], "missing")
        for dt in (NOW - timedelta(seconds=30), NOW + timedelta(seconds=2)):
            self.supervisor(updated_at=dt.isoformat())
            result = self.snapshot()
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["services"], [])

    def test_invalid_or_oversized_record_is_not_returned(self):
        (self.root / "status.json").write_text("x" * 70000)
        self.assertEqual(self.snapshot()["source"], "missing")
        (self.root / "status.json").write_text('{"phase":')
        self.assertEqual(self.snapshot()["source"], "missing")
        self.supervisor(phase="secret arbitrary text")
        self.assertEqual(self.snapshot()["source"], "missing")

    def test_runtime_stopped_and_bootstrap_are_not_healthy(self):
        for phase, expected in (("bootstrap", "warning"), ("stopped", "error")):
            self.supervisor(phase=phase)
            result = self.snapshot()
            self.assertEqual(result["status"], expected)
            self.assertFalse(result["services"])

    def test_service_state_and_job_failure_only_allowlisted_fields(self):
        self.supervisor()
        result = self.snapshot()
        services = {row["name"]: row for row in result["services"]}
        self.assertEqual(services["bot"]["status"], "ok")
        self.assertEqual(services["stock"]["status"], "warning")
        self.assertEqual(services["images"]["status"], "error")
        self.assertNotIn("thumbnails", services)
        self.assertEqual(result["jobs"][0]["status"], "ok")
        self.assertEqual(result["jobs"][1]["status"], "error")
        self.assertTrue(result["jobs"][1]["running"])
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertNotIn("secret", json.dumps(result))
        self.assertNotIn("pid", json.dumps(result))

    def test_cycle_is_consumed_only_for_current_process(self):
        self.supervisor()
        raw = {"pid": 43, "updated_at": NOW.isoformat(), "phase": "waiting",
               "last_result": "ok", "last_finished_at": NOW.isoformat(),
               "last_success_at": NOW.isoformat(), "interval_minutes": 10,
               "counts": {"published": 4, "errors": 0, "secret": "abc"}}
        self.write("stock_cycle.json", raw)
        row = self.snapshot()["services"][1]
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["cycle"]["counts"]["published"], 4)
        self.assertNotIn("secret", row["cycle"]["counts"])
        for bad in (dict(raw, pid=999), dict(raw, updated_at=(NOW - timedelta(minutes=10)).isoformat())):
            self.write("stock_cycle.json", bad)
            row = self.snapshot()["services"][1]
            self.assertIsNone(row["cycle"])
            self.assertEqual(row["status"], "warning")

    def test_partial_cycle_preserves_last_success_and_warns(self):
        self.supervisor()
        last = (NOW - timedelta(minutes=5)).isoformat()
        self.write("stock_cycle.json", {"pid": 43, "updated_at": NOW.isoformat(),
                   "phase": "waiting", "last_result": "partial", "last_success_at": last,
                   "counts": {"errors": 2}})
        row = self.snapshot()["services"][1]
        self.assertEqual(row["status"], "warning")
        self.assertEqual(row["cycle"]["counts"]["errors"], 2)
        self.assertEqual(row["cycle"]["last_success_at"], last)

    def test_old_job_success_is_not_current(self):
        self.supervisor(jobs={"catalog": {"last_success": (NOW - timedelta(hours=8)).isoformat(),
                                            "last_result": "OK", "interval_hours": 6}})
        self.assertEqual(self.snapshot()["jobs"][0]["status"], "warning")

    def test_public_runtime_not_connected_without_reading_files(self):
        with patch.object(status, "_read_record") as read:
            self.assertEqual(status.runtime_snapshot(NOW, None)["source"], "not_connected")
        read.assert_not_called()

    def test_warehouse_fresh_stale_and_missing(self):
        def row(code, minutes, runs):
            return SimpleNamespace(warehouse_code=code, last_completed_at=NOW - timedelta(minutes=minutes),
                                   completed_runs=runs, last_item_count=123)
        result = status.warehouse_summary([row("main", 30, 2), row("sample", 31, 1)], NOW)
        self.assertEqual([x["status"] for x in result], ["ok", "warning"])
        result = status.warehouse_summary([row("main", -1, 1)], NOW)
        self.assertEqual([x["status"] for x in result], ["unknown", "unknown"])
        self.assertIsNone(result[0]["item_count"])
        self.assertEqual(status.warehouse_summary([row("main", 1, 0)], NOW)[0]["status"], "unknown")

    def test_cycle_reporter_writes_fixed_fields_and_keeps_success(self):
        rep = telemetry.CycleReporter("images", 10, self.root)
        rep.begin()
        rep.finish("ok", {"published": 3, "url": "SECRET"})
        good = json.loads((self.root / "images_cycle.json").read_text())
        self.assertEqual(good["last_result"], "ok")
        self.assertEqual(good["counts"], {"published": 3})
        rep.begin()
        rep.finish("partial", {"errors": 1, "published": -1, "uploaded": True})
        partial = json.loads((self.root / "images_cycle.json").read_text())
        self.assertEqual(partial["counts"], {"errors": 1})
        self.assertEqual(partial["last_success_at"], good["last_success_at"])

    def test_cycle_telemetry_file_error_does_not_stop_worker(self):
        with patch.object(Path, "replace", side_effect=PermissionError()):
            rep = telemetry.CycleReporter("stock", 10, self.root)
            rep.begin()
            rep.finish("error")
        self.assertFalse(list(self.root.glob("*.partial")))


class StatusApiTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, app, path, cookie=None, *, host="localhost"):
        headers = {"Host": host}
        if cookie:
            headers["Cookie"] = f"ecz_classify={cookie}"
        req = make_mocked_request("GET", path, headers=headers, app=app)
        match = await app.router.resolve(req)
        req._match_info = match
        return await app.middlewares[0](req, match.handler)

    async def test_admin_only_and_no_read_before_authorization(self):
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", side_effect=lambda actor: actor == ACTOR), \
                patch("app.web.classification_app.system_snapshot", AsyncMock(return_value={"checked_at": "test"})) as load:
            sessions = Sessions()
            app = build_app(sessions=sessions)
            self.assertEqual((await self.request(app, "/system")).status, 302)
            self.assertEqual((await self.request(app, "/api/system/status")).status, 403)
            classifier = sessions.issue(7002)
            self.assertEqual((await self.request(app, "/system", classifier)).status, 302)
            self.assertEqual((await self.request(app, "/api/system/status", classifier)).status, 403)
            load.assert_not_awaited()
            admin = sessions.issue(ACTOR)
            response = await self.request(app, "/system", admin)
            self.assertEqual(response.status, 200)
            self.assertIn("admin_system.js?v=", response.text)
            self.assertIn('id="system-section"', response.text)
            response = await self.request(app, "/api/system/status", admin)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            load.assert_awaited_once_with(ACTOR, local=True)

    async def test_public_admin_uses_no_local_runtime(self):
        with patch("app.web.classification_auth.require_classification_admin"), \
                patch("app.web.classification_app.is_admin", return_value=True), \
                patch("app.web.classification_app.system_snapshot", AsyncMock(return_value={})) as load:
            sessions = Sessions()
            app = build_app(sessions=sessions, token="unit-test", public_origin="https://admin.example.test")
            response = await self.request(app, "/api/system/status", sessions.issue(ACTOR),
                                          host="admin.example.test")
            self.assertEqual(response.status, 200)
            load.assert_awaited_once_with(ACTOR, local=False)

    async def test_database_failure_does_not_expose_exception_or_fake_data(self):
        with patch.object(status, "_database_snapshot", AsyncMock(side_effect=RuntimeError("postgres://SECRET"))):
            with self.assertLogs(status.logger, "WARNING") as logged:
                result = await status.system_snapshot(ACTOR, local=False, now=NOW)
        self.assertEqual(result["database"]["status"], "error")
        self.assertIsNone(result["notifications"])
        self.assertNotIn("SECRET", json.dumps(result))
        self.assertNotIn("SECRET", " ".join(logged.output))

    async def test_read_only_snapshot_queries_and_safe_fields(self):
        session = AsyncMock()
        execute_results = []
        versions = MagicMock()
        versions.scalars.return_value.all.return_value = ["20261204_03"]
        grouped = MagicMock()
        grouped.all.return_value = [("pending", 2), ("failed", 1), ("sent", 3)]
        execute_results.extend([None, None, versions, grouped])
        session.execute.side_effect = execute_results
        session.scalars.return_value = MagicMock()
        session.scalars.return_value.all.return_value = []
        session.scalar.side_effect = [2, NOW, NOW, 4, 5]
        factory = MagicMock()
        factory.return_value.__aenter__.return_value = session
        with patch.object(status, "async_session_factory", factory), \
                patch.object(status, "classification_summary", AsyncMock(return_value={"total": 0, "counts": {}})):
            result = await status._database_snapshot(ACTOR, NOW)
        self.assertIn("READ ONLY", str(session.execute.await_args_list[0].args[0]))
        self.assertEqual(result["database"]["revisions"], ["20261204_03"])
        self.assertEqual(result["notifications"]["overdue"], 2)
        self.assertEqual(result["work"], {"registrations": 4, "supply_requests": 5})
        session.commit.assert_not_awaited()


@database_test
class StatusDatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_operational_snapshot_reads_real_test_schema(self):
        assert_test_database(engine)
        try:
            with patch("app.services.product_classification_service.is_admin", return_value=True):
                result = await status.system_snapshot(ACTOR, local=False)
            self.assertEqual(result["database"]["status"], "ok")
            self.assertTrue(result["database"]["revisions"])
            self.assertEqual([x["code"] for x in result["warehouses"]], ["main", "sample"])
            self.assertTrue(all(v >= 0 for v in result["notifications"]["counts"].values()))
            self.assertEqual(result["catalog"]["total"], sum(result["catalog"]["counts"].values()))
        finally:
            await engine.dispose()
