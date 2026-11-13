"""C1.1: покупки подтверждённого контрагента, синхронизация снимком.

В таблицах нет имён покупателей и телефонов. Внешний ID товара может
относиться к модификации, поэтому FK на stock_items намеренно нет.
"""
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Index,
    Integer, Numeric, String, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PurchaseHistoryLine(Base):
    __tablename__ = "purchase_history_lines"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False)
    source_kind: Mapped[str] = mapped_column(String(20), nullable=False)  # demand / salesreturn
    document_id: Mapped[str] = mapped_column(String(36), nullable=False)
    position_id: Mapped[str] = mapped_column(String(36), nullable=False)
    item_id: Mapped[str] = mapped_column(String(36), nullable=False)
    assortment_type: Mapped[str] = mapped_column(String(20), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)  # возвраты < 0
    # МойСклад отдаёт moment по МСК без UTC offset. Храним как локальное время МСК.
    moment_msk: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)

    __table_args__ = (
        CheckConstraint("source_kind IN ('demand','salesreturn')", name="ck_purchase_history_kind"),
        CheckConstraint("quantity <> 0", name="ck_purchase_history_nonzero_quantity"),
        CheckConstraint("assortment_type IN ('product','variant','bundle')", name="ck_purchase_history_assortment"),
        UniqueConstraint("client_id", "source_kind", "document_id", "position_id", name="uq_purchase_history_document_position"),
        Index("ix_purchase_history_client_moment", "client_id", "moment_msk"),
        Index("ix_purchase_history_client_item", "client_id", "item_id"),
    )


class PurchaseHistorySyncState(Base):
    __tablename__ = "purchase_history_sync_state"

    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="RESTRICT"), primary_key=True)
    counterparty_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end_exclusive: Mapped[date] = mapped_column(Date, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    demand_count: Mapped[int] = mapped_column(Integer, nullable=False)
    salesreturn_count: Mapped[int] = mapped_column(Integer, nullable=False)
    stored_lines: Mapped[int] = mapped_column(Integer, nullable=False)
    skipped_service_lines: Mapped[int] = mapped_column(Integer, nullable=False)
