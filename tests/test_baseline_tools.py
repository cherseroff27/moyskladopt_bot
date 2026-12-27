"""Regressions for distribution safety and test database boundaries."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from sqlalchemy.engine import make_url

from build_source_archive import build_archive
from tests.db_safety import assert_test_database


class SourceDistributionTests(unittest.TestCase):
    def test_quarantine_keeps_exact_originals_before_removing_them(self):
        from quarantine_legacy_tests import FOREIGN_FILES, quarantine
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in FOREIGN_FILES:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes((name + "\r\n").encode())
            output = quarantine(root)
            with zipfile.ZipFile(output) as archive:
                for name in FOREIGN_FILES:
                    self.assertEqual(archive.read(name), (name + "\r\n").encode())
                    self.assertFalse((root / name).exists())
            self.assertIsNone(quarantine(root))

    def test_distribution_excludes_local_secrets_databases_and_backups(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            files = {
                "app/main.py": "print('source')\n",
                "app/web/classification.html": '<link href="/classification.css"><script src="/classification.js"></script>',
                "app/web/classification.js": "console.log('source')",
                "app/web/classification.css": "body { margin: 0; }",
                "deploy/thumbnail_store/Dockerfile": "FROM python:3.13-slim",
                "deploy/thumbnail_store/.dockerignore": ".env*",
                "deploy/thumbnail_store/.env": "ECZ_UPLOAD_TOKEN=private",
                "start_local_bot.cmd": "@echo off\r\n",
                ".env": "BOT_TOKEN=never-ship-this-secret\n",
                ".env.manual": "BOT_TOKEN=another-private-secret\n",
                ".env.example": "BOT_TOKEN=\n",
                "app/.env": "PRIVATE=secret\n",
                "bot_database.db": "private data",
                "app/local.dump": "private backup",
                "backups/private.py": "secret",
                "app/__pycache__/bad.py": "secret",
                ".venv/package.py": "not source",
                "reports/private.txt": "not source",
            }
            for name, data in files.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(data)
            output = root / "dist/source.zip"
            manifest = build_archive(root, output)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(set(archive.namelist()), {
                    "app/main.py", "app/web/classification.html", "app/web/classification.js",
                    "app/web/classification.css", "start_local_bot.cmd", ".env.example", "SOURCE_MANIFEST.json",
                    "deploy/thumbnail_store/Dockerfile", "deploy/thumbnail_store/.dockerignore",
                })
                self.assertEqual(json.loads(archive.read("SOURCE_MANIFEST.json")), manifest)
                for row in manifest["files"]:
                    data = archive.read(row["path"])
                    self.assertEqual(hashlib.sha256(data).hexdigest(), row["sha256"])
            first = output.read_bytes()
            build_archive(root, output)
            self.assertEqual(output.read_bytes(), first)


class DatabaseBoundaryTests(unittest.TestCase):
    def test_revision_itself_rejects_main_database_before_ddl(self):
        from unittest.mock import Mock
        from alembic.script import ScriptDirectory
        from app.db.schema_audit import alembic_config
        revision = ScriptDirectory.from_config(alembic_config()).get_revision("20261203_01").module
        connection = Mock()
        connection.dialect.name = "postgresql"
        connection.scalar.return_value = "moyskladopt_bot_db"
        connection.engine.url = make_url("postgresql+asyncpg://test:dummy@localhost:55432/moyskladopt_bot_db")
        with patch.object(revision.context, "is_offline_mode", return_value=False), \
             patch.object(revision.op, "get_bind", return_value=connection), \
             self.assertRaisesRegex(RuntimeError, "restricted to local test"):
            revision.upgrade()
        connection.execute.assert_not_called()

    def test_network_boundary_blocks_live_http_and_all_unit_connections(self):
        import socket
        from run_tests import network_boundary
        for database in (False, True):
            with network_boundary(database=database), socket.socket() as sock:
                with self.assertRaisesRegex(RuntimeError, "сетевое"):
                    sock.connect(("127.0.0.1", 443))
                if not database:
                    with self.assertRaisesRegex(RuntimeError, "сетевое"):
                        sock.connect(("127.0.0.1", 55432))

    def test_production_database_remote_host_and_wrong_port_are_blocked(self):
        from types import SimpleNamespace
        valid = make_url("postgresql+asyncpg://test:dummy@localhost:55432/moyskladopt_bot_test_db")
        assert_test_database(SimpleNamespace(url=valid))
        for url in (valid.set(database="moyskladopt_bot_db"), valid.set(host="remote.example"),
                    valid.set(port=5432)):
            with self.subTest(url=url.render_as_string(hide_password=True)), self.assertRaises(RuntimeError):
                assert_test_database(SimpleNamespace(url=url))

    def test_failed_backup_blocks_migration_and_removes_partial_file(self):
        from types import SimpleNamespace
        import run_schema_migrations as cli
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "before.dump"
            with patch.object(cli.subprocess, "run", return_value=SimpleNamespace(
                returncode=1, stderr=b"test dump error",
            )), self.assertRaisesRegex(RuntimeError, "pg_dump"):
                cli.create_backup(output, pg_dump="pg_dump")
            self.assertFalse(output.exists())
            self.assertFalse(output.with_name(output.name + ".partial").exists())

    def test_existing_backup_is_never_overwritten(self):
        import run_schema_migrations as cli
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "before.dump"
            output.write_bytes(b"previous-backup")
            with patch.object(cli.subprocess, "run") as run, self.assertRaises(FileExistsError):
                cli.create_backup(output, pg_dump="pg_dump")
            run.assert_not_called()
            self.assertEqual(output.read_bytes(), b"previous-backup")
