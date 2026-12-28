"""Dedicated production DB boundary. No settings/engine imports at module load."""
from __future__ import annotations

import os

HOST = "ecz-postgres"
PORT = 5432
DATABASE = "ecz_bot_production_db"
USER = "ecz_db_owner"
MARKER = "ecz-bot-production-v1"
MODE = "ECZ_PRODUCTION_MODE"
BOOTSTRAP = "bootstrap"
RUNTIME = "runtime"
# In-process capability. An environment variable alone cannot enable Alembic.
_MIGRATION_PERMIT = object()
PERMIT_KEY = "ecz_production_bootstrap"


class ProductionSafetyError(RuntimeError):
    """Fixed diagnostic only; don't include secrets or connection URLs."""


def production_candidate(url):
    return (url.host == HOST or url.database == DATABASE or url.username == USER
            or bool(os.environ.get(MODE)))


def _assert_url_for_mode(url, expected_mode):
    if (getattr(url, "drivername", None) != "postgresql+asyncpg"
            or (url.host, url.port, url.database, url.username) != (HOST, PORT, DATABASE, USER)
            or os.environ.get(MODE) != expected_mode):
        raise ProductionSafetyError("Неверное production-окружение или адрес БД; операция запрещена")


def assert_production_url(url):
    _assert_url_for_mode(url, BOOTSTRAP)


def assert_runtime_url(url):
    _assert_url_for_mode(url, RUNTIME)


def validate_identity(row):
    """Server-side identity, independent of the client URL."""
    if (row["database"] != DATABASE or row["current_role"] != USER
            or row["login_role"] != USER or row["marker"] != MARKER
            or not 180000 <= row["version_num"] < 190000
            or row["superuser"] or row["create_role"] or row["create_db"]
            or row["replication"] or row["bypass_rls"] or not row["owns_database"]):
        raise ProductionSafetyError("Сервер не подтвердил изолированную production-БД PostgreSQL 18")


def _validate_connection_identity(connection):
    from sqlalchemy import text
    row = connection.execute(text("""
        SELECT current_database() AS database, current_user AS current_role,
               session_user AS login_role,
               shobj_description(d.oid, 'pg_database') AS marker,
               current_setting('server_version_num')::integer AS version_num,
               r.rolsuper AS superuser, r.rolcreaterole AS create_role,
               r.rolcreatedb AS create_db, r.rolreplication AS replication,
               r.rolbypassrls AS bypass_rls, d.datdba = r.oid AS owns_database
        FROM pg_database d JOIN pg_roles r ON r.rolname = current_user
        WHERE d.datname = current_database()
    """)).mappings().one()
    validate_identity(row)


def assert_production_connection(connection):
    assert_production_url(connection.engine.url)
    _validate_connection_identity(connection)


def assert_runtime_connection(connection):
    assert_runtime_url(connection.engine.url)
    _validate_connection_identity(connection)


def configure_bootstrap_migration(config, connection):
    """Only invoked by the fresh-schema bootstrapter after empty-schema check."""
    assert_production_connection(connection)
    config.attributes["connection"] = connection
    config.attributes[PERMIT_KEY] = _MIGRATION_PERMIT


def allows_bootstrap_migration(connection, config):
    # Alembic exposes context.config only inside an active environment.
    # A directly invoked revision or missing/malformed config must deny the
    # capability before any server-side identity check (fail closed).
    attributes = getattr(config, "attributes", None)
    if (not isinstance(attributes, dict)
            or attributes.get(PERMIT_KEY) is not _MIGRATION_PERMIT
            or attributes.get("connection") is not connection):
        return False
    assert_production_connection(connection)
    return True


def guard_migration_entry(connection, config):
    if production_candidate(connection.engine.url) and not allows_bootstrap_migration(connection, config):
        raise ProductionSafetyError("Прямой запуск Alembic на production запрещён; нужен bootstrap")


def guard_standalone_migration(url):
    if production_candidate(url):
        raise ProductionSafetyError("Прямой запуск Alembic на production запрещён; нужен bootstrap")
