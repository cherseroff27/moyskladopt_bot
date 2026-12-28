"""Two selectable confectionery roles; historical assignments remain readable."""
import re

from alembic import context, op
import sqlalchemy as sa

from app.db.production_safety import allows_bootstrap_migration

revision = '20261204_03'
down_revision = '20261204_02'
branch_labels = None
depends_on = None


def _guard():
    if context.is_offline_mode():
        raise RuntimeError('Business role migration requires online test PostgreSQL')
    connection = op.get_bind()
    if connection.dialect.name != 'postgresql':
        raise RuntimeError('Business role migration requires PostgreSQL')
    database = connection.scalar(sa.text('SELECT current_database()'))
    url = connection.engine.url
    if (not (database == 'moyskladopt_bot_test_db' or re.fullmatch(r'moyskladopt_migration_[0-9a-f]{32}', database or ''))
            or url.host not in {'localhost', '127.0.0.1', '::1'} or url.port != 55432) and not allows_bootstrap_migration(connection, getattr(context, "config", None)):
        raise RuntimeError('Business role migration is restricted to local test PostgreSQL on port 55432')
    return connection


def upgrade():
    _guard()
    op.execute(sa.text("UPDATE classification_business_types SET name='Кондитерская (ранее)', assignable=false WHERE code='confectionery'"))
    op.execute(sa.text("UPDATE classification_business_types SET name='Кондитеры-любители' WHERE code='confectioners'"))


def downgrade():
    _guard()
    op.execute(sa.text("UPDATE classification_business_types SET name='Кондитерская', assignable=true WHERE code='confectionery'"))
    op.execute(sa.text("UPDATE classification_business_types SET name='Кондитеры' WHERE code='confectioners'"))
