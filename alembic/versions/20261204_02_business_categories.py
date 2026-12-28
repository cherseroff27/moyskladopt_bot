"""Expand shared business reference without modifying existing assignments or history."""
import re

from alembic import context, op
import sqlalchemy as sa

from app.db.production_safety import allows_bootstrap_migration

revision = '20261204_02'
down_revision = '20261204_01'
branch_labels = None
depends_on = None

ADDED = (
    ('confectionery_production', 'Кондитерское производство'),
    ('confectioners', 'Кондитеры'),
    ('pizzeria', 'Пиццерия'),
    ('supermarket', 'Супермаркет'),
    ('sushi_asian', 'Суши и азиатская кухня'),
)


def _guard():
    if context.is_offline_mode():
        raise RuntimeError('Business reference migration requires online test PostgreSQL')
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        raise RuntimeError('Business reference migration requires PostgreSQL')
    database = connection.scalar(sa.text('SELECT current_database()'))
    url = connection.engine.url
    if (not (database == 'moyskladopt_bot_test_db' or re.fullmatch(r'moyskladopt_migration_[0-9a-f]{32}', database or ''))
            or url.host not in {'localhost', '127.0.0.1', '::1'} or url.port != 55432) and not allows_bootstrap_migration(connection, getattr(context, "config", None)):
        raise RuntimeError('Business reference migration is restricted to local test PostgreSQL on port 55432')
    return connection


def upgrade():
    _guard()
    table = sa.table('classification_business_types', sa.column('code', sa.String(32)),
                     sa.column('name', sa.String(100)), sa.column('assignable', sa.Boolean()))
    op.bulk_insert(table, [dict(code=code, name=name, assignable=True) for code, name in ADDED])


def downgrade():
    connection = _guard()
    codes = tuple(code for code, _ in ADDED)
    if connection.scalar(sa.text('SELECT count(*) FROM product_business_assignments WHERE business_code IN :codes').bindparams(sa.bindparam('codes', expanding=True)), {'codes': codes}):
        raise RuntimeError('New business categories are assigned; downgrade would lose classification data')
    if connection.scalar(sa.text("SELECT count(*) FROM product_classification_history WHERE before_data->'business_codes' ?| :codes OR after_data->'business_codes' ?| :codes").bindparams(sa.bindparam('codes', value=list(codes), type_=sa.ARRAY(sa.String())))):
        raise RuntimeError('New business categories occur in history; downgrade would invalidate audit data')
    for code in codes:
        op.execute(sa.text('DELETE FROM classification_business_types WHERE code = :code').bindparams(code=code))
