"""Stock monitoring MVP: stock items, events and sync state.

Revision ID: 20261031_01
Revises: c54b56237e9e
"""
from alembic import op
import sqlalchemy as sa

revision = "20261031_01"
down_revision = "c54b56237e9e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stock_items",
        sa.Column("moysklad_id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(512), nullable=False),
        sa.Column("article", sa.String(150), nullable=True),
        sa.Column("stock", sa.Numeric(24, 6), nullable=False),
        sa.Column("reserve", sa.Numeric(24, 6), nullable=False),
        sa.Column("free_on_hand", sa.Numeric(24, 6), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "stock_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("moysklad_id", sa.String(36), sa.ForeignKey("stock_items.moysklad_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("quantity_before", sa.Numeric(24, 6), nullable=False),
        sa.Column("quantity_after", sa.Numeric(24, 6), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_stock_events_moysklad_id", "stock_events", ["moysklad_id"])
    op.create_table(
        "stock_sync_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("completed_runs", sa.Integer(), nullable=False),
        sa.Column("last_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_item_count", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("stock_sync_state")
    op.drop_index("ix_stock_events_moysklad_id", table_name="stock_events")
    op.drop_table("stock_events")
    op.drop_table("stock_items")
