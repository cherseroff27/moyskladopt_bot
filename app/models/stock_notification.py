"""Transactional outbox для адресных Telegram-уведомлений о наличии товара."""
from datetime import datetime
from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, Index,
    Integer, String, UniqueConstraint, func, text,
)
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class StockNotification(Base):
    __tablename__ = "stock_notifications"
    __table_args__ = (
        UniqueConstraint("event_id", "client_id", name="uq_stock_notification_event_client"),
        CheckConstraint("status IN ('pending', 'sending', 'sent', 'failed', 'skipped')", name="ck_stock_notification_status"),
        CheckConstraint("source IN ('subscription', 'personal')", name="ck_stock_notification_source"),
        Index("ix_stock_notification_ready", "status", "next_attempt_at"),
        Index("uq_personal_stock_open_client", "client_id", unique=True,
              postgresql_where=text("source = 'personal' AND status IN ('pending', 'sending')")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[int] = mapped_column(
        ForeignKey("stock_warehouse_events.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    client_id: Mapped[int] = mapped_column(
        ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="pending")
    source: Mapped[str] = mapped_column(String(12), nullable=False, server_default="subscription")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lock_token: Mapped[str | None] = mapped_column(String(36))
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
