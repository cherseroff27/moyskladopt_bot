"""Ручные назначения независимы от складских снимков и автоматических рекомендаций."""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Identity, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ClassificationBusinessType(Base):
    __tablename__ = "classification_business_types"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    assignable: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))


class ClassificationProduct(Base):
    __tablename__ = "classification_products"
    item_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    assortment_type: Mapped[str] = mapped_column(String(12), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    article: Mapped[str | None] = mapped_column(String(150))
    group_id: Mapped[str | None] = mapped_column(String(36))
    group_path: Mapped[str] = mapped_column(String(2048), nullable=False, server_default="")
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_working: Mapped[bool] = mapped_column(Boolean, nullable=False)
    in_catalog: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("assortment_type IN ('product','variant','bundle')", name="ck_classification_product_type"),
        CheckConstraint("item_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'", name="ck_classification_product_uuid"),
    )


class ProductClassificationState(Base):
    __tablename__ = "product_classification_states"
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("classification_products.item_id", ondelete="RESTRICT"), primary_key=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="new", index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    updated_by: Mapped[int | None] = mapped_column(BigInteger)
    note: Mapped[str | None] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("status IN ('new','classified','none','deferred')", name="ck_classification_state_status"),
        CheckConstraint("version >= 0", name="ck_classification_state_version"),
        CheckConstraint("(version = 0 AND status = 'new' AND updated_by IS NULL) OR (version > 0 AND updated_by IS NOT NULL AND updated_by > 0)", name="ck_classification_state_actor"),
    )


class ProductBusinessAssignment(Base):
    __tablename__ = "product_business_assignments"
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("product_classification_states.item_id", ondelete="RESTRICT"), primary_key=True)
    business_code: Mapped[str] = mapped_column(String(32), ForeignKey("classification_business_types.code", ondelete="RESTRICT"), primary_key=True)


class ProductClassificationHistory(Base):
    __tablename__ = "product_classification_history"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    item_id: Mapped[str] = mapped_column(String(36), ForeignKey("product_classification_states.item_id", ondelete="RESTRICT"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    actor_telegram_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    before_data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    after_data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint("item_id", "version", name="uq_classification_history_version"),
        CheckConstraint("version > 0 AND actor_telegram_id > 0", name="ck_classification_history_actor_version"),
        CheckConstraint("jsonb_typeof(before_data) = 'object' AND jsonb_typeof(after_data) = 'object'", name="ck_classification_history_data"),
    )
