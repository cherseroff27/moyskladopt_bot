"""Добровольное согласие и частота рекомендаций о наличии."""
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PersonalStockPreference(Base):
    __tablename__ = "personal_stock_preferences"
    __table_args__ = (
        CheckConstraint("interval_hours IN (24, 72)", name="ck_personal_stock_interval"),
    )

    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True)
    enabled_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    interval_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    last_contact_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
