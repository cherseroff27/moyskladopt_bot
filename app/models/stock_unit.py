"""Подтверждённые единицы измерения каталога (получены через GET МойСклад)."""
from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column
from app.db.base import Base


class StockUnit(Base):
    __tablename__ = "stock_product_units"

    moysklad_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("stock_items.moysklad_id", ondelete="CASCADE"), primary_key=True,
    )
    unit_name: Mapped[str] = mapped_column(String(60), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
