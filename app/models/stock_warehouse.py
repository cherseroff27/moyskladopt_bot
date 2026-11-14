"""Остатки и события отдельно для каждой физической точки ЕЦЗ."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

WAREHOUSE_CODES = ("main", "sample")
WAREHOUSE_NAMES = {"main": "Основной склад", "sample": "Образцовый"}
RESTOCK_EVENT = "became_available"
DOCUMENT_ARRIVAL_EVENT = "document_arrival"


class WarehouseStockItem(Base):
    __tablename__ = "stock_warehouse_items"
    __table_args__ = (CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_stock_warehouse_items_code"),)

    moysklad_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("stock_items.moysklad_id", ondelete="CASCADE"), primary_key=True
    )
    warehouse_code: Mapped[str] = mapped_column(String(12), primary_key=True)
    stock: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    reserve: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    free_on_hand: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WarehouseStockEvent(Base):
    __tablename__ = "stock_warehouse_events"
    __table_args__ = (CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_stock_warehouse_events_code"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    moysklad_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("stock_items.moysklad_id", ondelete="RESTRICT"), index=True, nullable=False
    )
    warehouse_code: Mapped[str] = mapped_column(String(12), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    quantity_before: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    quantity_after: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WarehouseStockSyncState(Base):
    __tablename__ = "stock_warehouse_sync_state"
    warehouse_code: Mapped[str] = mapped_column(String(12), primary_key=True)
    completed_runs: Mapped[int] = mapped_column(Integer, nullable=False)
    last_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_item_count: Mapped[int] = mapped_column(Integer, nullable=False)
