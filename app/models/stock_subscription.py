"""Добровольные подписки: отдельно по товару и физическому складу."""
from datetime import datetime
from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class StockSubscription(Base):
    __tablename__ = "stock_subscriptions"
    __table_args__ = (
        # Сохраняем историческое имя ограничения для совместимости с существующими сервисами и тестами.
        UniqueConstraint("client_id", "moysklad_id", "warehouse_code", name="uq_stock_subscriptions_client_item"),
        CheckConstraint("warehouse_code IN ('main', 'sample')", name="ck_stock_subscriptions_warehouse"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True)
    moysklad_id: Mapped[str] = mapped_column(ForeignKey("stock_items.moysklad_id", ondelete="CASCADE"), nullable=False, index=True)
    warehouse_code: Mapped[str] = mapped_column(String(12), nullable=False, default="main", server_default="main")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
