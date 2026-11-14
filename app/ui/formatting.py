"""Единое отображение количества и времени в Telegram."""

from datetime import datetime, timezone
from decimal import Decimal

from app.core.time import MSK


def format_quantity(value: Decimal | int | str) -> str:
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def format_msk(value: datetime, *, with_year: bool = True) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    pattern = "%d.%m.%Y %H:%M" if with_year else "%d.%m %H:%M"
    return f"{value.astimezone(MSK):{pattern}} МСК"
