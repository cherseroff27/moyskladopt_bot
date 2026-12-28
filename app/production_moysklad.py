"""D5.1: bounded read-only preflight of the production MoySklad connection.

This entrypoint deliberately does not import Settings, any DB module, the
existing API singleton, or Telegram. It receives only a dedicated token.
"""
from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal, InvalidOperation
import json
import logging
import os
import re
import sys
from urllib.parse import urlsplit
from uuid import UUID

from app.core.warehouse_identity import EXPECTED_STORE_NAMES, WAREHOUSE_IDS

API = "https://api.moysklad.ru"
ROOT = "/api/remap/1.2"
LIMIT = 5
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MODE = "ECZ_MOYSKLAD_CHECK_MODE"
MODE_VALUE = "read-only"
TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]{20,512}={0,2}")
_FORBIDDEN = ("BOT_TOKEN", "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "DB_PASSWORD",
              "ECZ_BOT_TOKEN", "ECZ_DB_PASSWORD", "ECZ_POSTGRES_ADMIN_PASSWORD",
              "DB_HOST", "DB_NAME", "DB_USER", "DATABASE_URL",
              "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS")


class MoyskladCheckError(RuntimeError):
    """Fixed diagnostics; never include URLs, payloads, headers or secrets."""


def validate_token(token):
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        raise MoyskladCheckError("Не задан корректный токен МойСклад")
    return token


def validate_environment(environ=None):
    environ = os.environ if environ is None else environ
    if environ.get(MODE) != MODE_VALUE:
        raise MoyskladCheckError("Проверка разрешена только в изолированном read-only режиме")
    if any(environ.get(key) for key in _FORBIDDEN):
        raise MoyskladCheckError("Для проверки МойСклад не нужны токены Telegram, миниатюр или секреты БД")
    return validate_token(environ.get("MOYSKLAD_TOKEN"))


def uid(value):
    try:
        if not isinstance(value, str):
            raise ValueError()
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise MoyskladCheckError("API вернул некорректный идентификатор") from exc


def validate_store(payload, code):
    if not isinstance(payload, dict) or uid(payload.get("id")) != WAREHOUSE_IDS[code]:
        raise MoyskladCheckError(f"Склад {code}: идентификатор не совпадает")
    name = payload.get("name")
    if not isinstance(name, str) or name.strip().casefold() != EXPECTED_STORE_NAMES[code].casefold():
        raise MoyskladCheckError(f"Склад {code}: название не совпадает с согласованным")
    if payload.get("archived") is not False:
        raise MoyskladCheckError(f"Склад {code}: не подтверждено, что склад действующий")


def page(payload, label, *, size_required):
    if not isinstance(payload, dict) or not isinstance(payload.get("rows"), list):
        raise MoyskladCheckError(f"{label}: неверная структура отчёта")
    rows = payload["rows"]
    if not 1 <= len(rows) <= LIMIT or any(not isinstance(row, dict) for row in rows):
        raise MoyskladCheckError(f"{label}: пустая или некорректная выборка")
    meta = payload.get("meta")
    if meta is None and not size_required:
        return rows, None
    if not isinstance(meta, dict):
        raise MoyskladCheckError(f"{label}: отсутствуют метаданные")
    size = meta.get("size")
    if size is None and not size_required:
        return rows, None
    if type(size) is not int or size < len(rows) or len(rows) != min(size, LIMIT):
        raise MoyskladCheckError(f"{label}: неверный размер выборки")
    return rows, size


def item_id(row):
    raw = row.get("assortmentId") or row.get("id")
    if raw is not None:
        return uid(raw)
    meta = row.get("meta")
    href = meta.get("href") if isinstance(meta, dict) else None
    if not isinstance(href, str):
        raise MoyskladCheckError("Строка отчёта не содержит идентификатор товара")
    # Only parse reference; no request is ever issued to meta.href.
    try:
        path = urlsplit(href).path.rstrip("/")
    except ValueError as exc:
        raise MoyskladCheckError("Некорректная ссылка на товар") from exc
    if "/entity/" not in path:
        raise MoyskladCheckError("Некорректная ссылка на товар")
    return uid(path.rsplit("/", 1)[-1])


def number(value):
    if type(value) not in (int, float, str):
        raise MoyskladCheckError("Отчёт не содержит числовые stock/reserve")
    try:
        if not Decimal(str(value)).is_finite():
            raise InvalidOperation()
    except (InvalidOperation, ValueError) as exc:
        raise MoyskladCheckError("Отчёт содержит недопустимое числовое значение") from exc


def validate_stock_page(payload, *, by_store=False):
    label = "Остатки по складам" if by_store else "Общие остатки"
    rows, size = page(payload, label, size_required=by_store)
    ids = set()
    for row in rows:
        key = item_id(row)
        if key in ids:
            raise MoyskladCheckError(f"{label}: повтор товара")
        ids.add(key)
        if not by_store:
            number(row.get("stock"))
            number(row.get("reserve"))
            continue
        parts = row.get("stockByStore")
        if not isinstance(parts, list):
            raise MoyskladCheckError(f"{label}: отсутствует stockByStore")
        seen = set()
        for part in parts:
            if not isinstance(part, dict):
                raise MoyskladCheckError(f"{label}: неверная строка склада")
            meta = part.get("meta")
            href = meta.get("href") if isinstance(meta, dict) else None
            try:
                path = urlsplit(href).path.rstrip("/") if isinstance(href, str) else ""
            except ValueError as exc:
                raise MoyskladCheckError(f"{label}: некорректная ссылка на склад") from exc
            if "/entity/store/" not in path:
                raise MoyskladCheckError(f"{label}: отсутствует ссылка на склад")
            store_id = uid(path.rsplit("/", 1)[-1])
            if store_id in seen:
                raise MoyskladCheckError(f"{label}: повтор склада у товара")
            seen.add(store_id)
            number(part.get("stock"))
            number(part.get("reserve"))
    return len(rows), size


def validate_assortment_page(payload):
    rows, size = page(payload, "Ассортимент", size_required=True)
    ids = set()
    for row in rows:
        key = uid(row.get("id"))
        meta = row.get("meta")
        if key in ids or not isinstance(meta, dict) or not isinstance(meta.get("type"), str):
            raise MoyskladCheckError("Ассортимент: некорректная строка")
        ids.add(key)
    return len(rows), size


async def get_json(client, path, label, *, params=None):
    import httpx
    # Paths and parameters are internal constants, no API-provided redirects or links.
    try:
        async with client.stream("GET", path, params=params) as response:
            if response.status_code != 200:
                raise MoyskladCheckError(f"{label}: HTTP {response.status_code}")
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise MoyskladCheckError(f"{label}: превышен лимит размера ответа")
                body.extend(chunk)
            try:
                return json.loads(body)
            except (ValueError, UnicodeError) as exc:
                raise MoyskladCheckError(f"{label}: ответ не JSON") from exc
    except httpx.HTTPError as exc:
        raise MoyskladCheckError(f"{label}: сетевой сбой ({type(exc).__name__})") from exc


async def probe(client, *, emit=print):
    for code, store_id in WAREHOUSE_IDS.items():
        payload = await get_json(client, f"{ROOT}/entity/store/{store_id}", f"Склад {code}")
        validate_store(payload, code)
        emit(f"[MS CHECK] {code}: {EXPECTED_STORE_NAMES[code]}; UUID и активность проверены")

    checks = [
        (f"{ROOT}/entity/assortment", "Ассортимент",
         {"filter": "archived=true;archived=false", "groupBy": "variant"},
         validate_assortment_page),
        (f"{ROOT}/report/stock/all", "Общие остатки",
         {"stockMode": "all"}, validate_stock_page),
        (f"{ROOT}/report/stock/bystore", "Остатки по складам",
         {"stockMode": "all", "groupBy": "variant"},
         lambda payload: validate_stock_page(payload, by_store=True)),
    ]
    for path, label, params, validator in checks:
        payload = await get_json(client, path, label, params={**params, "limit": LIMIT, "offset": 0})
        count, total = validator(payload)
        total_text = str(total) if total is not None else "не указан"
        emit(f"[MS CHECK] {label}: HTTP 200; проверено строк {count}; meta.size: {total_text}")
    emit("[MS CHECK] OK: только 5 GET-запросов; БД, Telegram и запись в МойСклад не использовались")


async def run():
    token = validate_environment()
    import httpx
    async with httpx.AsyncClient(
        base_url=API,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json;charset=utf-8"},
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=False, trust_env=False,
    ) as client:
        await probe(client, emit=lambda line: print(line, flush=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check"])
    parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run())
    except MoyskladCheckError as exc:
        print(f"[MS CHECK] ОШИБКА: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[MS CHECK] ОШИБКА: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
