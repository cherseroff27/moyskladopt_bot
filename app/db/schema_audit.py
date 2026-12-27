"""Read-only schema inventory. Never reads customer rows or changes the schema."""
from datetime import datetime, timezone
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from app.db.base import Base
import app.models  # noqa: F401 - register the complete metadata

ROOT = Path(__file__).resolve().parents[2]


def alembic_config():
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return config


def inspect_schema(connection, *, count_rows=False):
    inspector = inspect(connection)
    tables = {}
    existing = inspector.get_table_names(schema="public")
    for name in sorted(existing):
        columns = inspector.get_columns(name, schema="public")
        table = {
            "columns": [{
                "name": c["name"], "type": str(c["type"]),
                "nullable": c["nullable"], "default": c.get("default"),
                "identity": c.get("identity"),
            } for c in columns],
            "primary_key": inspector.get_pk_constraint(name, schema="public"),
            "foreign_keys": inspector.get_foreign_keys(name, schema="public"),
            "unique_constraints": inspector.get_unique_constraints(name, schema="public"),
            "checks": inspector.get_check_constraints(name, schema="public"),
            "indexes": inspector.get_indexes(name, schema="public"),
        }
        if count_rows:
            quoted = connection.dialect.identifier_preparer.quote(name)
            table["row_count"] = connection.scalar(text(f"SELECT count(*) FROM public.{quoted}"))
        tables[name] = table
    context = MigrationContext.configure(connection, opts={
        "compare_type": True, "compare_server_default": True,
    })
    differences = [repr(diff) for diff in compare_metadata(context, Base.metadata)]
    # Alembic does not detect CHECK and PK changes in autogenerate.
    for name, model in Base.metadata.tables.items():
        if name not in tables:
            continue
        found = tables[name]
        if found["primary_key"]["constrained_columns"] != [c.name for c in model.primary_key]:
            differences.append(f"primary_key: {name}")
        from sqlalchemy import CheckConstraint
        expected = {c.name for c in model.constraints if isinstance(c, CheckConstraint)}
        actual = {c["name"] for c in found["checks"]}
        for check in sorted(expected - actual):
            differences.append(f"missing_check: {name}.{check}")
        for check in sorted(actual - expected):
            differences.append(f"unexpected_check: {name}.{check}")
        for check in found["checks"]:
            if check.get("dialect_options", {}).get("not_valid"):
                differences.append(f"unvalidated_check: {name}.{check['name']}")
    revisions = list(context.get_current_heads())
    heads = list(ScriptDirectory.from_config(alembic_config()).get_heads())
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "database": connection.scalar(text("SELECT current_database()")),
        "server_version": connection.scalar(text("SHOW server_version")),
        "read_only": connection.scalar(text("SHOW transaction_read_only")),
        "alembic_current": revisions, "alembic_head": heads,
        "model_table_count": len(Base.metadata.tables),
        "differences": differences,
        "ok": not differences and set(revisions) == set(heads),
        "tables": tables,
    }
