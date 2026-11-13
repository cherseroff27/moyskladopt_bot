"""Правила предупреждения о снижении свободного остатка."""
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import Mapping

DECREASE_EVENT = "availability_decreased"
LOW_STOCK_DEMO = "low_stock_demo"


@dataclass(frozen=True)
class LowStockPolicy:
    drop_percent: int = 50
    limit: Decimal = Decimal("5")
    limits_by_unit: Mapping[str, Decimal] = field(default_factory=dict)
    cooldown_hours: int = 24

    def __post_init__(self) -> None:
        if not 1 <= self.drop_percent <= 99 or not 1 <= self.cooldown_hours <= 168:
            raise ValueError("Падение должно быть 1–99%, интервал — 1–168 часов")
        if any(not cap.is_finite() or cap <= 0 for cap in (self.limit, *self.limits_by_unit.values())):
            raise ValueError("Порог остатка должен быть положительным числом")

    @property
    def cooldown(self) -> timedelta:
        return timedelta(hours=self.cooldown_hours)

    def threshold(self, unit: str | None) -> Decimal:
        return self.limits_by_unit.get((unit or "").strip().casefold(), self.limit)

    def qualifies(self, before: Decimal, after: Decimal, unit: str | None) -> bool:
        return 0 < after <= self.threshold(unit) and after * 100 <= before * (100 - self.drop_percent)
