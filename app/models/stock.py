"""Храним остатки и события отдельно от регистрационных данных клиентов."""
from decimal import Decimal

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StockItem(Base):
    __tablename__ = "stock_items"

    moysklad_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    article: Mapped[str | None] = mapped_column(String(150), nullable=True)
    stock: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    reserve: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    free_on_hand: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    last_seen_at = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockEvent(Base):
    __tablename__ = "stock_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    moysklad_id: Mapped[str] = mapped_column(ForeignKey("stock_items.moysklad_id", ondelete="RESTRICT"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    quantity_before = mapped_column(Numeric(24, 6), nullable=False)
    quantity_after = mapped_column(Numeric(24, 6), nullable=False)
    detected_at = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class StockSyncState(Base):
    __tablename__ = "stock_sync_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    completed_runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_completed_at = mapped_column(DateTime(timezone=True), nullable=True)
    last_item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
