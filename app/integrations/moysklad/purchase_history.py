"""Read-only JSON API МойСклад: отгрузки и возвраты одного контрагента.

Все GET ограничены конкретным agent, временным интервалом и пределом
документов. При неполной странице / сетевой ошибке прекращаем синхронизацию.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from urllib.parse import urlsplit

import httpx

from app.integrations.moysklad.client import get_moysklad_http_client

API_ROOT = "/api/remap/1.2/entity"
API_ORIGIN = "https://api.moysklad.ru"
DOCUMENT_KINDS = ("demand", "salesreturn")


def strict_uuid(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, AttributeError, ValueError) as exc:
        raise ValueError("Некорректный UUID в данных МойСклад") from exc


def reference_identity(value: object, *, expected_types: tuple[str, ...]) -> tuple[str, str]:
    """Не доверяем произвольной ссылке из API или пользовательскому вводу."""
    if not isinstance(value, dict):
        raise ValueError("Отсутствует ссылка на сущность МойСклад")
    meta = value.get("meta")
    if not isinstance(meta, dict):
        raise ValueError("Отсутствует meta.href")
    href = meta.get("href")
    if not isinstance(href, str):
        raise ValueError("Некорректная ссылка meta.href")
    parsed = urlsplit(href)
    segments = parsed.path.strip("/").split("/")
    if (parsed.scheme != "https" or parsed.netloc != "api.moysklad.ru"
            or parsed.query or parsed.fragment
            or len(segments) != 6 or segments[:4] != ["api", "remap", "1.2", "entity"]):
        raise ValueError("Неожиданный формат ссылки сущности МойСклад")
    entity_type, raw_id = segments[4], segments[5]
    if entity_type not in expected_types:
        raise ValueError(f"Недопустимый тип сущности: {entity_type}")
    return entity_type, strict_uuid(raw_id)


async def _get_json(path: str, params: dict) -> dict:
    client = get_moysklad_http_client()
    for attempt in range(3):
        try:
            response = await client.get(path, params=params, timeout=httpx.Timeout(30.0, connect=10.0))
            if response.status_code in (429, 502, 503, 504) and attempt < 2:
                # Не логируем ни токен, ни URL с клиентским UUID.
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("МойСклад вернул не объект JSON")
            return payload
        except (httpx.TimeoutException, httpx.ConnectError):
            if attempt == 2:
                raise
            await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError("Не удалось прочитать ответ МойСклад")


async def _pages(path: str, params: dict, *, max_rows: int, page_size: int) -> list[dict]:
    if not 1 <= max_rows <= 20000:
        raise ValueError("Недопустимый лимит страниц")
    result: list[dict] = []
    offset = 0
    while True:
        if offset >= max_rows:
            # Отдельным запросом выясним, есть ли дополнительные строки.
            payload = await _get_json(path, {**params, "limit": 1, "offset": offset})
            meta = payload.get("meta", {})
            if (isinstance(meta, dict) and isinstance(meta.get("size"), int)
                    and meta["size"] <= offset):
                break
            if isinstance(meta, dict) and isinstance(meta.get("size"), int):
                if meta["size"] > offset:
                    raise RuntimeError("Лимит документов/позиций достигнут: снимок неполный, запись запрещена")
                break
            raise RuntimeError("Ответ API не подтверждает полноту данных на границе лимита")
        count = min(page_size, max_rows - offset)
        payload = await _get_json(path, {**params, "limit": count, "offset": offset})
        rows = payload.get("rows")
        meta = payload.get("meta")
        if not isinstance(rows, list) or not isinstance(meta, dict):
            raise ValueError("МойСклад вернул неполную страницу: нет rows/meta")
        if not all(isinstance(row, dict) for row in rows):
            raise ValueError("Некорректный элемент страницы МойСклад")
        size = meta.get("size")
        if not isinstance(size, int) or size < 0:
            raise ValueError("Отсутствует достоверный meta.size: не можем проверить полноту")
        if len(rows) > count or offset + len(rows) > size:
            raise ValueError("Нарушен размер страницы МойСклад")
        if offset < size and not rows:
            raise RuntimeError("МойСклад вернул пустую промежуточную страницу")
        result.extend(rows)
        offset += len(rows)
        if offset >= size:
            break
        if len(rows) < count:
            raise RuntimeError("Неполная страница МойСклад: снимок не будет сохранён")
    return result


@dataclass(frozen=True)
class RawDocument:
    kind: str
    payload: dict
    positions: list[dict]


async def fetch_counterparty_documents(
    counterparty_id: str, start: datetime, end: datetime,
    *, max_documents_per_type: int = 500, max_positions_per_document: int = 2000,
) -> list[RawDocument]:
    """Фильтрация по UUID проверенного контрагента и moment (МСК)."""
    uid = strict_uuid(counterparty_id)
    if start >= end or not 20 <= max_documents_per_type <= 2000:
        raise ValueError("Недопустимый временной интервал или лимит документов")
    agent_href = f"{API_ORIGIN}{API_ROOT}/counterparty/{uid}"
    filter_value = (f"agent={agent_href};"
                    f"moment>={start:%Y-%m-%d %H:%M:%S};"
                    f"moment<{end:%Y-%m-%d %H:%M:%S};isDeleted=false")
    documents: list[RawDocument] = []
    for kind in DOCUMENT_KINDS:
        path = f"{API_ROOT}/{kind}"
        doc_rows = await _pages(path, {"filter": filter_value}, max_rows=max_documents_per_type, page_size=100)
        for doc in doc_rows:
            # Непроведённые документы не считаем фактическими продажами.
            if doc.get("applicable") is not True or doc.get("deleted") is True:
                continue
            source_type, source_id = reference_identity(doc.get("agent"), expected_types=("counterparty",))
            if source_id != uid:
                raise ValueError("Ответ API содержит документ другого контрагента")
            doc_id = strict_uuid(doc.get("id"))
            positions = await _pages(
                f"{path}/{doc_id}/positions", {},
                max_rows=max_positions_per_document, page_size=1000,
            )
            documents.append(RawDocument(kind=kind, payload=doc, positions=positions))
    return documents
