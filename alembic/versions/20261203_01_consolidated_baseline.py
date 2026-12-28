"""Consolidate the existing bot schema, including tables from legacy apply scripts.

Revision ID: 20261203_01
Revises: 20261102_03

The schema below is frozen. Do not import application models into this revision.
Existing data and notification watermarks are never changed by this migration.
"""
import re

from alembic import context, op
import sqlalchemy as sa

from app.db.production_safety import allows_bootstrap_migration

revision = "20261203_01"
down_revision = "20261102_03"
branch_labels = None
depends_on = None


def baseline_metadata():
    metadata = sa.MetaData()

    sa.Table('clients', metadata,
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('telegram_id', sa.BigInteger(), nullable=False),
        sa.Column('full_name', sa.String(length=150), nullable=True),
        sa.Column('phone', sa.String(length=30), nullable=True),
        sa.Column('business_type', sa.String(length=100), nullable=True),
        sa.Column('moysklad_id', sa.String(length=36), nullable=True),
        sa.Column('registration_status', sa.String(length=30), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('organization_name', sa.String(length=200), nullable=True),
        sa.UniqueConstraint('telegram_id', name=None),
    )
    sa.Table('stock_arrival_documents', metadata,
        sa.Column('kind', sa.String(length=10), primary_key=True, nullable=False),
        sa.Column('document_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('number', sa.String(), nullable=False),
        sa.Column('moment_msk', sa.DateTime(), nullable=False),
        sa.Column('warehouse_code', sa.String(length=12), nullable=False),
        sa.Column('active', sa.Boolean(), nullable=False),
        sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("(kind = 'supply' AND warehouse_code = 'main') OR (kind = 'move' AND warehouse_code = 'sample')", name='ck_stock_arrival_route'),
    )
    sa.Index('ix_stock_arrival_moment', metadata.tables['stock_arrival_documents'].c['moment_msk'], unique=False)
    sa.Table('stock_arrival_notification_start', metadata,
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False, autoincrement=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint('id = 1', name='ck_stock_arrival_notification_start'),
    )
    sa.Table('stock_items', metadata,
        sa.Column('moysklad_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(length=512), nullable=False),
        sa.Column('article', sa.String(length=150), nullable=True),
        sa.Column('stock', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('reserve', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('free_on_hand', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
    )
    sa.Table('stock_sync_state', metadata,
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('completed_runs', sa.Integer(), nullable=False),
        sa.Column('last_completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_item_count', sa.Integer(), nullable=False),
    )
    sa.Table('stock_warehouse_sync_state', metadata,
        sa.Column('warehouse_code', sa.String(length=12), primary_key=True, nullable=False),
        sa.Column('completed_runs', sa.Integer(), nullable=False),
        sa.Column('last_completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_item_count', sa.Integer(), nullable=False),
    )
    sa.Table('personal_stock_preferences', metadata,
        sa.Column('client_id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('enabled_since', sa.DateTime(timezone=True), nullable=True),
        sa.Column('interval_hours', sa.Integer(), nullable=False),
        sa.Column('last_contact_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint('interval_hours IN (24, 72)', name='ck_personal_stock_interval'),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='CASCADE'),
    )
    sa.Table('purchase_history_lines', metadata,
        sa.Column('id', sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('source_kind', sa.String(length=20), nullable=False),
        sa.Column('document_id', sa.String(length=36), nullable=False),
        sa.Column('position_id', sa.String(length=36), nullable=False),
        sa.Column('item_id', sa.String(length=36), nullable=False),
        sa.Column('assortment_type', sa.String(length=20), nullable=False),
        sa.Column('quantity', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('moment_msk', sa.DateTime(), nullable=False),
        sa.CheckConstraint("assortment_type IN ('product','variant','bundle')", name='ck_purchase_history_assortment'),
        sa.CheckConstraint("source_kind IN ('demand','salesreturn')", name='ck_purchase_history_kind'),
        sa.CheckConstraint('quantity <> 0', name='ck_purchase_history_nonzero_quantity'),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='RESTRICT'),
        sa.UniqueConstraint('client_id', 'source_kind', 'document_id', 'position_id', name='uq_purchase_history_document_position'),
    )
    sa.Index('ix_purchase_history_client_item', metadata.tables['purchase_history_lines'].c['client_id'], metadata.tables['purchase_history_lines'].c['item_id'], unique=False)
    sa.Index('ix_purchase_history_client_moment', metadata.tables['purchase_history_lines'].c['client_id'], metadata.tables['purchase_history_lines'].c['moment_msk'], unique=False)
    sa.Table('purchase_history_sync_state', metadata,
        sa.Column('client_id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('counterparty_id', sa.String(length=36), nullable=True),
        sa.Column('window_start', sa.Date(), nullable=False),
        sa.Column('window_end_exclusive', sa.Date(), nullable=False),
        sa.Column('synced_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('demand_count', sa.Integer(), nullable=False),
        sa.Column('salesreturn_count', sa.Integer(), nullable=False),
        sa.Column('stored_lines', sa.Integer(), nullable=False),
        sa.Column('skipped_service_lines', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='RESTRICT'),
    )
    sa.Table('registration_decisions', metadata,
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('admin_telegram_id', sa.BigInteger(), nullable=False),
        sa.Column('decision', sa.String(length=30), nullable=False),
        sa.Column('moysklad_id', sa.String(length=36), nullable=True),
        sa.Column('verification_method', sa.String(length=100), nullable=True),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='RESTRICT'),
    )
    sa.Index('ix_registration_decisions_client_id', metadata.tables['registration_decisions'].c['client_id'], unique=False)
    sa.Table('stock_arrival_items', metadata,
        sa.Column('kind', sa.String(length=10), primary_key=True, nullable=False),
        sa.Column('document_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('item_kind', sa.String(length=15), primary_key=True, nullable=False),
        sa.Column('item_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('name', sa.String(), nullable=True),
        sa.Column('quantity', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.CheckConstraint("item_kind IN ('product', 'variant', 'bundle', 'consignment')", name='ck_stock_arrival_item_kind'),
        sa.CheckConstraint('quantity > 0', name='ck_stock_arrival_quantity'),
        sa.ForeignKeyConstraint(['kind', 'document_id'], ['stock_arrival_documents.kind', 'stock_arrival_documents.document_id'], name=None, ondelete='CASCADE'),
    )
    sa.Index('ix_stock_arrival_item', metadata.tables['stock_arrival_items'].c['item_id'], unique=False)
    sa.Table('stock_events', metadata,
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column('moysklad_id', sa.String(length=36), nullable=False),
        sa.Column('event_type', sa.String(length=40), nullable=False),
        sa.Column('quantity_before', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('quantity_after', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('detected_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='RESTRICT'),
    )
    sa.Index('ix_stock_events_moysklad_id', metadata.tables['stock_events'].c['moysklad_id'], unique=False)
    sa.Table('stock_product_units', metadata,
        sa.Column('moysklad_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('unit_name', sa.String(length=60), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='CASCADE'),
    )
    sa.Table('stock_subscriptions', metadata,
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('moysklad_id', sa.String(length=36), nullable=False),
        sa.Column('warehouse_code', sa.String(length=12), nullable=False, server_default='main'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name='ck_stock_subscriptions_warehouse'),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='CASCADE'),
        sa.UniqueConstraint('client_id', 'moysklad_id', 'warehouse_code', name='uq_stock_subscriptions_client_item'),
    )
    sa.Index('ix_stock_subscriptions_client_id', metadata.tables['stock_subscriptions'].c['client_id'], unique=False)
    sa.Index('ix_stock_subscriptions_moysklad_id', metadata.tables['stock_subscriptions'].c['moysklad_id'], unique=False)
    sa.Table('stock_warehouse_events', metadata,
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column('moysklad_id', sa.String(length=36), nullable=False),
        sa.Column('warehouse_code', sa.String(length=12), nullable=False),
        sa.Column('event_type', sa.String(length=40), nullable=False),
        sa.Column('quantity_before', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('quantity_after', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('detected_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name='ck_stock_warehouse_events_code'),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='RESTRICT'),
    )
    sa.Index('ix_stock_warehouse_events_moysklad_id', metadata.tables['stock_warehouse_events'].c['moysklad_id'], unique=False)
    sa.Index('ix_stock_warehouse_events_warehouse_code', metadata.tables['stock_warehouse_events'].c['warehouse_code'], unique=False)
    sa.Table('stock_warehouse_items', metadata,
        sa.Column('moysklad_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('warehouse_code', sa.String(length=12), primary_key=True, nullable=False),
        sa.Column('stock', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('reserve', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('free_on_hand', sa.Numeric(precision=24, scale=6), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name='ck_stock_warehouse_items_code'),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='CASCADE'),
    )
    sa.Table('supply_requests', metadata,
        sa.Column('id', sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('moysklad_id', sa.String(length=36), nullable=True),
        sa.Column('product_name', sa.String(length=512), nullable=False),
        sa.Column('warehouse_code', sa.String(length=10), nullable=False),
        sa.Column('quantity', sa.Numeric(precision=24, scale=3), nullable=False),
        sa.Column('unit', sa.String(length=32), nullable=False),
        sa.Column('comment', sa.String(length=500), nullable=True),
        sa.Column('status', sa.String(length=20), nullable=False, server_default='new'),
        sa.Column('token', sa.String(length=32), nullable=False),
        sa.Column('last_admin_id', sa.BigInteger(), nullable=True),
        sa.Column('staff_comment', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.CheckConstraint('quantity > 0 AND quantity <= 1000000', name='ck_supply_requests_quantity'),
        sa.CheckConstraint("status IN ('new','reviewing','planned','ordered','fulfilled','declined','cancelled')", name='ck_supply_requests_status'),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name='ck_supply_requests_warehouse'),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['moysklad_id'], ['stock_items.moysklad_id'], name=None, ondelete='RESTRICT'),
        sa.UniqueConstraint('token', name=None),
    )
    sa.Index('ix_supply_requests_client_id', metadata.tables['supply_requests'].c['client_id'], unique=False)
    sa.Index('ix_supply_requests_status_created', metadata.tables['supply_requests'].c['status'], metadata.tables['supply_requests'].c['created_at'], unique=False)
    sa.Index('uq_supply_requests_open_catalog', metadata.tables['supply_requests'].c['client_id'], metadata.tables['supply_requests'].c['moysklad_id'], metadata.tables['supply_requests'].c['warehouse_code'], unique=True, postgresql_where=sa.text("moysklad_id IS NOT NULL AND status IN ('new','reviewing','planned','ordered')"))
    sa.Table('stock_arrival_events', metadata,
        sa.Column('kind', sa.String(length=10), primary_key=True, nullable=False),
        sa.Column('document_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('item_kind', sa.String(length=15), primary_key=True, nullable=False),
        sa.Column('item_id', sa.String(length=36), primary_key=True, nullable=False),
        sa.Column('event_id', sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(['kind', 'document_id'], ['stock_arrival_documents.kind', 'stock_arrival_documents.document_id'], name=None, ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['event_id'], ['stock_warehouse_events.id'], name=None, ondelete='RESTRICT'),
        sa.UniqueConstraint('event_id', name=None),
    )
    sa.Table('stock_arrival_restock_windows', metadata,
        sa.Column('event_id', sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column('previous_snapshot_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['event_id'], ['stock_warehouse_events.id'], name=None, ondelete='CASCADE'),
    )
    sa.Table('stock_notifications', metadata,
        sa.Column('id', sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column('event_id', sa.BigInteger(), nullable=False),
        sa.Column('client_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=12), nullable=False, server_default='pending'),
        sa.Column('source', sa.String(length=12), nullable=False, server_default='subscription'),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('locked_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('lock_token', sa.String(length=36), nullable=True),
        sa.Column('last_error', sa.String(length=300), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("source IN ('subscription', 'personal')", name='ck_stock_notification_source'),
        sa.CheckConstraint("status IN ('pending', 'sending', 'sent', 'failed', 'skipped')", name='ck_stock_notification_status'),
        sa.ForeignKeyConstraint(['client_id'], ['clients.id'], name=None, ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['event_id'], ['stock_warehouse_events.id'], name=None, ondelete='CASCADE'),
        sa.UniqueConstraint('event_id', 'client_id', name='uq_stock_notification_event_client'),
    )
    sa.Index('ix_stock_notification_ready', metadata.tables['stock_notifications'].c['status'], metadata.tables['stock_notifications'].c['next_attempt_at'], unique=False)
    sa.Index('ix_stock_notifications_client_id', metadata.tables['stock_notifications'].c['client_id'], unique=False)
    sa.Index('ix_stock_notifications_event_id', metadata.tables['stock_notifications'].c['event_id'], unique=False)
    sa.Index('uq_personal_stock_open_client', metadata.tables['stock_notifications'].c['client_id'], unique=True, postgresql_where=sa.text("source = 'personal' AND status IN ('pending', 'sending')"))
    sa.Table('supply_request_history', metadata,
        sa.Column('id', sa.BigInteger(), primary_key=True, nullable=False),
        sa.Column('request_id', sa.BigInteger(), nullable=False),
        sa.Column('actor_telegram_id', sa.BigInteger(), nullable=False),
        sa.Column('from_status', sa.String(length=20), nullable=True),
        sa.Column('to_status', sa.String(length=20), nullable=False),
        sa.Column('comment', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.ForeignKeyConstraint(['request_id'], ['supply_requests.id'], name=None, ondelete='RESTRICT'),
    )
    sa.Index('ix_supply_request_history_request_id', metadata.tables['supply_request_history'].c['request_id'], unique=False)
    return metadata


CORE_TABLES = frozenset({
    "clients", "registration_decisions", "stock_items", "stock_events", "stock_sync_state",
    "stock_subscriptions", "stock_warehouse_items", "stock_warehouse_events",
    "stock_warehouse_sync_state", "stock_notifications",
})
# Only these known historical omissions may be filled in an existing table.
ADDITIVE_COLUMNS = frozenset({
    ("stock_notifications", "source"),
    ("purchase_history_sync_state", "counterparty_id"),
})


def _fail(table, detail):
    raise RuntimeError(
        f"Baseline migration stopped: {table}: {detail}. "
        "Unexpected schema drift requires review; existing data was not rewritten."
    )


def _sql(value):
    return re.sub(r"\s+", " ", str(value)).strip()


def _default(value):
    if value is None:
        return None
    value = re.sub(r"::(?:character varying|text|integer|bigint)", "", str(value))
    if re.fullmatch(r"'-?\d+'", value):
        value = value[1:-1]
    return _sql(value)


def _check_columns(bind, table):
    inspector = sa.inspect(bind)
    actual = {c["name"]: c for c in inspector.get_columns(table.name)}
    expected = {c.name: c for c in table.columns}
    extra = sorted(actual.keys() - expected.keys())
    if extra:
        _fail(table.name, "unexpected columns: " + ", ".join(extra))
    for name, column in expected.items():
        if name not in actual:
            if (table.name, name) in ADDITIVE_COLUMNS:
                op.add_column(table.name, column._copy())
                continue
            _fail(table.name, "missing column " + name)
        found = actual[name]
        if found["type"].compile(dialect=bind.dialect) != column.type.compile(dialect=bind.dialect):
            _fail(table.name, "incompatible type for " + name)
        if found["nullable"] != column.nullable:
            _fail(table.name, "incompatible nullability for " + name)
        if bool(found.get("identity")) != (column.identity is not None):
            _fail(table.name, "incompatible identity for " + name)
        wanted = None
        if column.server_default is not None and column.identity is None:
            argument = column.server_default.arg
            wanted = str(sa.literal(argument).compile(
                dialect=bind.dialect, compile_kwargs={"literal_binds": True}
            )) if isinstance(argument, str) else str(argument)
        # PostgreSQL SERIAL uses nextval; ORM autoincrement has no explicit default.
        if not (column.primary_key and column.autoincrement is not False) and column.identity is None:
            if _default(found.get("default")) != _default(wanted):
                _fail(table.name, "incompatible default for " + name)
    primary_key = inspector.get_pk_constraint(table.name)["constrained_columns"]
    if list(primary_key) != [c.name for c in table.primary_key]:
        _fail(table.name, "incompatible primary key")


def _canonical_expressions(bind, table):
    """Let PostgreSQL itself normalize casts, parentheses and IN/ANY syntax.

    The temporary table contains no data and no foreign keys. It is removed in
    this transaction. This avoids treating a same-named but different CHECK or
    partial index as a valid legacy object.
    """
    expressions = {
        c.name: str(c.sqltext) for c in table.constraints
        if isinstance(c, sa.CheckConstraint)
    }
    for index in table.indexes:
        predicate = index.dialect_options["postgresql"].get("where")
        if predicate is not None:
            expressions["predicate_" + index.name] = str(predicate)
    if not expressions:
        return {}
    probe = sa.Table(
        "_ecz_baseline_expression_probe", sa.MetaData(),
        *(sa.Column(c.name, c.type) for c in table.columns),
        *(sa.CheckConstraint(sql, name=name) for name, sql in expressions.items()),
        prefixes=["TEMPORARY"], postgresql_on_commit="DROP",
    )
    probe.create(bind)
    try:
        schema = bind.scalar(sa.text(
            "SELECT nspname FROM pg_namespace WHERE oid = pg_my_temp_schema()"
        ))
        return _check_expressions(bind, schema + "." + probe.name)
    finally:
        probe.drop(bind)


def _check_expressions(bind, table_name):
    return dict(bind.execute(sa.text(
        "SELECT conname, pg_get_expr(conbin, conrelid, false) "
        "FROM pg_constraint WHERE contype = 'c' AND conrelid = to_regclass(:table_name)"
    ), {"table_name": table_name}).all())


def _reconcile_constraints(bind, table):
    inspector = sa.inspect(bind)
    desired_expressions = _canonical_expressions(bind, table)
    checks = {c["name"]: c for c in inspector.get_check_constraints(table.name)}
    actual_checks = _check_expressions(bind, "public." + table.name)
    desired_checks = {c.name: c for c in table.constraints if isinstance(c, sa.CheckConstraint)}
    if checks.keys() - desired_checks.keys():
        _fail(table.name, "unexpected CHECK constraints")
    for name, check in desired_checks.items():
        if name not in checks:
            op.create_check_constraint(name, table.name, str(check.sqltext))
        elif (_sql(actual_checks[name]) != _sql(desired_expressions[name])
              or checks[name].get("dialect_options", {}).get("not_valid", False)):
            _fail(table.name, "incompatible CHECK " + name)

    uniques = inspector.get_unique_constraints(table.name)
    for constraint in table.constraints:
        if not isinstance(constraint, sa.UniqueConstraint):
            continue
        columns = [c.name for c in constraint.columns]
        by_name = next((c for c in uniques if constraint.name and c["name"] == constraint.name), None)
        if by_name and by_name["column_names"] != columns:
            _fail(table.name, "incompatible UNIQUE " + constraint.name)
        matches = [c for c in uniques if c["column_names"] == columns]
        if not matches:
            op.create_unique_constraint(constraint.name, table.name, columns)
        elif constraint.name and matches[0]["name"] != constraint.name:
            # Services use ON CONFLICT ON CONSTRAINT with stable names.
            _fail(table.name, "unexpected name for UNIQUE " + constraint.name)

    foreign_keys = inspector.get_foreign_keys(table.name)
    desired_foreign_keys = [c for c in table.constraints if isinstance(c, sa.ForeignKeyConstraint)]
    for constraint in desired_foreign_keys:
        columns = [c.name for c in constraint.columns]
        matches = [f for f in foreign_keys if f["constrained_columns"] == columns]
        target = [e.column.name for e in constraint.elements]
        target_table = constraint.elements[0].column.table.name
        if not matches:
            op.create_foreign_key(constraint.name, table.name, target_table, columns,
                                  target, ondelete=constraint.ondelete)
        elif len(matches) != 1 or (
            matches[0]["referred_table"] != target_table
            or matches[0]["referred_columns"] != target
            or matches[0].get("referred_schema") not in (None, "public")
            or matches[0].get("options", {}).get("ondelete") != constraint.ondelete
        ):
            _fail(table.name, "incompatible foreign key on " + ", ".join(columns))
    if len(foreign_keys) > len(desired_foreign_keys):
        _fail(table.name, "unexpected foreign keys")

    indexes = {i["name"]: i for i in inspector.get_indexes(table.name) if not i.get("duplicates_constraint")}
    wanted_indexes = {i.name: i for i in table.indexes}
    if indexes.keys() - wanted_indexes.keys():
        _fail(table.name, "unexpected indexes: " + ", ".join(sorted(indexes.keys() - wanted_indexes.keys())))
    for name, index in wanted_indexes.items():
        if name not in indexes:
            index.create(bind)
            continue
        found = indexes[name]
        if found["column_names"] != [c.name for c in index.columns] or bool(found["unique"]) != bool(index.unique):
            _fail(table.name, "incompatible index " + name)
        actual_predicate = found.get("dialect_options", {}).get("postgresql_where")
        expected_predicate = desired_expressions.get("predicate_" + name)
        if (actual_predicate is None) != (expected_predicate is None):
            _fail(table.name, "incompatible partial index " + name)
        if actual_predicate is not None and _sql(actual_predicate) != _sql(expected_predicate):
            _fail(table.name, "incompatible predicate for " + name)


def upgrade():
    if context.is_offline_mode():
        raise RuntimeError("This adoption migration requires an online PostgreSQL schema inspection")
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("The baseline migration supports PostgreSQL only")
    database = bind.scalar(sa.text("SELECT current_database()"))
    url = bind.engine.url
    allowed_database = database == "moyskladopt_bot_test_db" or bool(
        re.fullmatch(r"moyskladopt_migration_[0-9a-f]{32}", database)
    )
    if (not allowed_database or url.host not in {"localhost", "127.0.0.1", "::1"} or url.port != 55432) and not allows_bootstrap_migration(bind, getattr(context, "config", None)):
        raise RuntimeError("Baseline migration is restricted to local test PostgreSQL on port 55432")
    bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    metadata = baseline_metadata()
    existing = set(sa.inspect(bind).get_table_names())
    missing_core = CORE_TABLES - existing
    if missing_core:
        _fail("public", "missing Alembic core tables: " + ", ".join(sorted(missing_core)))
    for table in metadata.sorted_tables:
        if table.name in existing:
            _check_columns(bind, table)
        else:
            table.create(bind)
        _reconcile_constraints(bind, table)
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    comparison = MigrationContext.configure(bind, opts={
        "compare_type": True, "compare_server_default": True,
    })
    differences = compare_metadata(comparison, metadata)
    if differences:
        _fail("public", "schema differs from the frozen baseline: " + repr(differences))
    # No inserts: in particular, do not activate arrival notifications or reset
    # an existing notification start time, outbox, subscriptions or sync state.


def downgrade():
    raise RuntimeError(
        "Automatic downgrade is disabled: this revision may adopt pre-existing tables. "
        "Restore the verified pre-migration pg_dump into a separate database for rollback."
    )
