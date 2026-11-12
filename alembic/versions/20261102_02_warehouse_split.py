"""Two physical warehouse snapshots and location-specific subscriptions.

Revision ID: 20261102_02
Revises: 20261102_01
"""
from alembic import op
import sqlalchemy as sa

revision = "20261102_02"
down_revision = "20261102_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stock_warehouse_items",
        sa.Column("moysklad_id", sa.String(36), sa.ForeignKey("stock_items.moysklad_id", ondelete="CASCADE"), primary_key=True),
        sa.Column("warehouse_code", sa.String(12), primary_key=True),
        sa.Column("stock", sa.Numeric(24, 6), nullable=False),
        sa.Column("reserve", sa.Numeric(24, 6), nullable=False),
        sa.Column("free_on_hand", sa.Numeric(24, 6), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_stock_warehouse_items_code"),
    )
    op.create_table(
        "stock_warehouse_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("moysklad_id", sa.String(36), sa.ForeignKey("stock_items.moysklad_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("warehouse_code", sa.String(12), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("quantity_before", sa.Numeric(24, 6), nullable=False),
        sa.Column("quantity_after", sa.Numeric(24, 6), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_stock_warehouse_events_code"),
    )
    op.create_index("ix_stock_warehouse_events_moysklad_id", "stock_warehouse_events", ["moysklad_id"])
    op.create_index("ix_stock_warehouse_events_warehouse_code", "stock_warehouse_events", ["warehouse_code"])
    op.create_table(
        "stock_warehouse_sync_state",
        sa.Column("warehouse_code", sa.String(12), primary_key=True),
        sa.Column("completed_runs", sa.Integer(), nullable=False),
        sa.Column("last_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_item_count", sa.Integer(), nullable=False),
    )

    # Существующая подписка раньше относилась к любому складу.
    # При миграции сохраняем тот же смысл: одна строка 'main' и новая 'sample'.
    op.add_column("stock_subscriptions", sa.Column("warehouse_code", sa.String(12), nullable=False, server_default="main"))
    op.drop_constraint("uq_stock_subscriptions_client_item", "stock_subscriptions", type_="unique")
    op.create_unique_constraint(
        "uq_stock_subscriptions_client_item", "stock_subscriptions",
        ["client_id", "moysklad_id", "warehouse_code"],
    )
    op.create_check_constraint(
        "ck_stock_subscriptions_warehouse", "stock_subscriptions",
        "warehouse_code IN ('main', 'sample')",
    )
    op.execute(sa.text("""
        INSERT INTO stock_subscriptions (client_id, moysklad_id, warehouse_code, created_at)
        SELECT client_id, moysklad_id, 'sample', created_at
        FROM stock_subscriptions WHERE warehouse_code = 'main'
    """))


def downgrade() -> None:
    # При обратной миграции подписки по второму складу теряются.
    op.execute(sa.text("DELETE FROM stock_subscriptions WHERE warehouse_code = 'sample'"))
    op.drop_constraint("ck_stock_subscriptions_warehouse", "stock_subscriptions", type_="check")
    op.drop_constraint("uq_stock_subscriptions_client_item", "stock_subscriptions", type_="unique")
    op.drop_column("stock_subscriptions", "warehouse_code")
    op.create_unique_constraint(
        "uq_stock_subscriptions_client_item", "stock_subscriptions", ["client_id", "moysklad_id"]
    )
    op.drop_table("stock_warehouse_sync_state")
    op.drop_index("ix_stock_warehouse_events_warehouse_code", table_name="stock_warehouse_events")
    op.drop_index("ix_stock_warehouse_events_moysklad_id", table_name="stock_warehouse_events")
    op.drop_table("stock_warehouse_events")
    op.drop_table("stock_warehouse_items")
