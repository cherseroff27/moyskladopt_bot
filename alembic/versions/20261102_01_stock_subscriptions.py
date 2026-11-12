"""User opt-in subscriptions to stock items.

Revision ID: 20261102_01
Revises: 20261031_01
"""
from alembic import op
import sqlalchemy as sa

revision = "20261102_01"
down_revision = "20261031_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stock_subscriptions",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("moysklad_id", sa.String(36), sa.ForeignKey("stock_items.moysklad_id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("client_id", "moysklad_id", name="uq_stock_subscriptions_client_item"),
    )
    op.create_index("ix_stock_subscriptions_client_id", "stock_subscriptions", ["client_id"])
    op.create_index("ix_stock_subscriptions_moysklad_id", "stock_subscriptions", ["moysklad_id"])


def downgrade() -> None:
    op.drop_index("ix_stock_subscriptions_moysklad_id", table_name="stock_subscriptions")
    op.drop_index("ix_stock_subscriptions_client_id", table_name="stock_subscriptions")
    op.drop_table("stock_subscriptions")
