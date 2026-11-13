"""Документы поступления и их позиции из МойСклад."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class StockArrivalDocument(Base):
    __tablename__ = "stock_arrival_documents"
    __table_args__ = (
        CheckConstraint(
            "(kind = 'supply' AND warehouse_code = 'main') OR "
            "(kind = 'move' AND warehouse_code = 'sample')",
            name="ck_stock_arrival_route",
        ),
        Index("ix_stock_arrival_moment", "moment_msk"),
    )

    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    number: Mapped[str] = mapped_column(String, nullable=False)
    moment_msk: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    warehouse_code: Mapped[str] = mapped_column(String(12), nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    items: Mapped[list["StockArrivalItem"]] = relationship(cascade="all, delete-orphan", lazy="raise")


class StockArrivalItem(Base):
    __tablename__ = "stock_arrival_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ("kind", "document_id"), ("stock_arrival_documents.kind", "stock_arrival_documents.document_id"),
            ondelete="CASCADE",
        ),
        CheckConstraint("quantity > 0", name="ck_stock_arrival_quantity"),
        CheckConstraint("item_kind IN ('product', 'variant', 'bundle', 'consignment')",
                        name="ck_stock_arrival_item_kind"),
        Index("ix_stock_arrival_item", "item_id"),
    )

    kind: Mapped[str] = mapped_column(String(10), primary_key=True)
    document_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    item_kind: Mapped[str] = mapped_column(String(15), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str | None] = mapped_column(String)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
