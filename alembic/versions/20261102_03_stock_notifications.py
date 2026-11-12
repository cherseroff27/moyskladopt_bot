"""Адресная очередь уведомлений о складских событиях.

Revision ID: 20261102_03
Revises: 20261102_02
"""
from alembic import op
import sqlalchemy as sa

revision = "20261102_03"
down_revision = "20261102_02"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stock_notifications",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("event_id", sa.BigInteger(), sa.ForeignKey("stock_warehouse_events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("locked_until", sa.DateTime(timezone=True)),
        sa.Column("lock_token", sa.String(36)),
        sa.Column("last_error", sa.String(300)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("event_id", "client_id", name="uq_stock_notification_event_client"),
        sa.CheckConstraint("status IN ('pending', 'sending', 'sent', 'failed', 'skipped')", name="ck_stock_notification_status"),
    )
    op.create_index("ix_stock_notifications_event_id", "stock_notifications", ["event_id"])
    op.create_index("ix_stock_notifications_client_id", "stock_notifications", ["client_id"])
    op.create_index("ix_stock_notification_ready", "stock_notifications", ["status", "next_attempt_at"])


def downgrade() -> None:
    op.drop_index("ix_stock_notification_ready", table_name="stock_notifications")
    op.drop_index("ix_stock_notifications_client_id", table_name="stock_notifications")
    op.drop_index("ix_stock_notifications_event_id", table_name="stock_notifications")
    op.drop_table("stock_notifications")
