"""Чистая бизнес-логика определения изменений товарной доступности."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

from app.integrations.moysklad.stock import StockRow


@dataclass(frozen=True)
class AvailabilityEvent:
    moysklad_id: str
    name: str
    kind: str
    before: Decimal
    after: Decimal


def detect_availability_events(
    incoming: list[StockRow],
    previous: Mapping[str, Decimal],
    *,
    has_baseline: bool,
) -> list[AvailabilityEvent]:
    """Не считаем первый снимок поступлением; отсутствие строки — не ноль.

    Доступно СЕЙЧАС = max(фактический остаток - резерв, 0).
    Увеличение могло произойти после снятия резерва, а не из-за приёмки.
    """
    if not has_baseline:
        return []

    found: list[AvailabilityEvent] = []
    for item in incoming:
        before = previous.get(item.moysklad_id, Decimal("0"))
        after = item.free_on_hand
        if before <= 0 < after:
            kind = "became_available"
        elif after > before > 0:
            kind = "availability_increased"
        else:
            continue
        found.append(AvailabilityEvent(item.moysklad_id, item.name, kind, before, after))
    return found
