"""Чтение товарных групп из отчёта остатков по UUID ассортимента."""
from __future__ import annotations

import httpx

from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.purchase_history import _pages
from app.integrations.moysklad.stock import STOCK_PATH
from app.integrations.moysklad.stock_warehouse import item_id_from_row


def group_path(folder: object) -> str:
    if not isinstance(folder, dict):
        return ""
    path = folder.get("pathName")
    parts = [part.strip() for part in path.split("/") if part.strip()] if isinstance(path, str) else []
    name = folder.get("name")
    if isinstance(name, str) and name.strip():
        name = name.strip()
        if not parts or parts[-1] != name:
            parts.append(name)
    return " / ".join(parts)


async def fetch_catalog_groups() -> dict[str, str]:
    try:
        rows = await _pages(STOCK_PATH, {"stockMode": "all"}, max_rows=20000, page_size=1000)
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"МойСклад вернул HTTP {exc.response.status_code} при загрузке товарных групп.") from exc
    except httpx.RequestError as exc:
        raise RuntimeError("Не удалось загрузить товарные группы из МоегоСклада.") from exc
    finally:
        await close_moysklad_http_client()

    groups = {}
    for row in rows:
        item_id = item_id_from_row(row)
        if item_id in groups:
            raise ValueError("МойСклад вернул повторяющийся UUID в отчёте с группами")
        groups[item_id] = group_path(row.get("folder"))
    return groups
