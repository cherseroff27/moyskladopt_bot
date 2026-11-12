"""Запрос на закупку к будущей поставке; не заказ и не резерв МойСклад."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer,
    Numeric, String, Text, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class SupplyRequest(Base):
    __tablename__ = "supply_requests"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="RESTRICT"), nullable=False, index=True)
    moysklad_id: Mapped[str | None] = mapped_column(ForeignKey("stock_items.moysklad_id", ondelete="RESTRICT"), nullable=True)
    product_name: Mapped[str] = mapped_column(String(512), nullable=False)
    warehouse_code: Mapped[str] = mapped_column(String(10), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(24, 3), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    comment: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="new")
    token: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    last_admin_id: Mapped[int | None] = mapped_column(BigInteger)
    staff_comment: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("quantity > 0 AND quantity <= 1000000", name="ck_supply_requests_quantity"),
        CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_supply_requests_warehouse"),
        CheckConstraint("status IN ('new','reviewing','planned','ordered','fulfilled','declined','cancelled')", name="ck_supply_requests_status"),
        Index("ix_supply_requests_status_created", "status", "created_at"),
        # По одной открытой заявке на идентичный товар и склад на одного клиента.
        Index("uq_supply_requests_open_catalog", "client_id", "moysklad_id", "warehouse_code", unique=True,
              postgresql_where=text("moysklad_id IS NOT NULL AND status IN ('new','reviewing','planned','ordered')")),
    )


class SupplyRequestHistory(Base):
    __tablename__ = "supply_request_history"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(ForeignKey("supply_requests.id", ondelete="RESTRICT"), index=True, nullable=False)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(20))
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    comment: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
