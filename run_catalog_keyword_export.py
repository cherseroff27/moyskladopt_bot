"""Выгрузка ассортимента и продаж МоегоСклада для настройки рекомендаций ЕЦЗ."""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

TEST_DB = "moyskladopt_bot_test_db"
ARCHIVE_FILTER = "archived=true;archived=false"
EXCLUDED_GROUP = "НЕ РАБОЧИЕ ТОВАРЫ"
GOODS_TYPES = ("product", "variant", "bundle", "consignment")
HEADERS = (
    "Срез", "Вид бизнеса", "Начало периода МСК", "Конец периода МСК (исключая)",
    "UUID товара", "Тип позиции", "UUID родительского товара", "Товар", "Товарная группа",
    "Артикул", "Единица учёта", "В архиве", "Продано", "Возвращено", "Чистые продажи",
    "Контрагентов с привязкой в сегменте", "Покупателей товара", "Документов продажи",
)


@dataclass(frozen=True)
class CatalogEntry:
    item_id: str
    kind: str
    parent_id: str
    name: str
    group: str
    article: str
    unit: str
    archived: bool | None


@dataclass
class SegmentSales:
    sold: Decimal = Decimal(0)
    returned: Decimal = Decimal(0)
    buyers: set[str] = field(default_factory=set)
    documents: set[str] = field(default_factory=set)


def clean(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


async def fetch_catalog() -> dict[str, CatalogEntry]:
    from app.integrations.moysklad.catalog_groups import group_path
    from app.integrations.moysklad.purchase_history import API_ROOT, _pages, reference_identity, strict_uuid
    from app.services.stock_units_service import _meta_uuid

    # Справочник ассортимента включает позиции даже при нулевом остатке.
    rows = await _pages(
        f"{API_ROOT}/assortment", {"filter": ARCHIVE_FILTER, "stockMode": "all"},
        max_rows=20000, page_size=1000,
    )
    unit_rows = await _pages(f"{API_ROOT}/uom", {}, max_rows=20000, page_size=1000)
    units = {strict_uuid(row["id"]): clean(row.get("name")) for row in unit_rows}
    folders = {}
    if any(row.get("productFolder") and not clean(row.get("pathName"))
           and not group_path(row["productFolder"]) for row in rows):
        folder_rows = await _pages(f"{API_ROOT}/productfolder", {"filter": ARCHIVE_FILTER},
                                   max_rows=20000, page_size=1000)
        folders = {strict_uuid(row["id"]): group_path(row) for row in folder_rows}
    catalog = {}
    for row in rows:
        kind, item_id = reference_identity(row, expected_types=GOODS_TYPES + ("service",))
        if kind == "service":
            continue
        if item_id in catalog or not clean(row.get("name")):
            raise ValueError("В справочнике ассортимента есть дубль UUID или позиция без названия")
        folder = row.get("productFolder")
        unit = row.get("uom")
        catalog[item_id] = CatalogEntry(
            item_id=item_id, kind=kind, parent_id=_meta_uuid(row.get("product")) or "",
            name=clean(row["name"]),
            group=clean(row.get("pathName")) or group_path(folder) or folders.get(_meta_uuid(folder), ""),
            article=clean(row.get("article")),
            unit=(clean(unit.get("name")) or units.get(_meta_uuid(unit), "")) if isinstance(unit, dict) else "",
            archived=row.get("archived") if type(row.get("archived")) is bool else None,
        )
    if not catalog:
        raise ValueError("МойСклад вернул пустой товарный каталог")
    for item_id, item in catalog.items():
        parent = catalog.get(item.parent_id)
        if parent is not None:
            archived = parent.archived if parent.archived is True or item.archived is None else item.archived
            catalog[item_id] = replace(
                item, group=item.group or parent.group, unit=item.unit or parent.unit, archived=archived,
            )
    return catalog


def exclude_nonworking_group(catalog: dict[str, CatalogEntry]) -> dict[str, CatalogEntry]:
    excluded_name = EXCLUDED_GROUP.casefold()
    excluded_ids = {
        item_id for item_id, item in catalog.items()
        if any(clean(part).casefold() == excluded_name for part in item.group.split("/"))
    }
    return {
        item_id: item for item_id, item in catalog.items()
        if item_id not in excluded_ids and item.parent_id not in excluded_ids
    }


async def read_business_links(excluded_ids: set[int]) -> dict[str, str]:
    from sqlalchemy import select, text

    from app.db.database import async_session_factory, engine
    from app.handlers.registration import BUSINESS_TYPES
    from app.integrations.moysklad.purchase_history import strict_uuid
    from app.models.client import Client
    from app.services.business_catalog import BUSINESS_RULES, catalog_words

    business_aliases = {
        catalog_words(alias): BUSINESS_TYPES[aliases[0]]
        for aliases, _ in BUSINESS_RULES for alias in aliases
    }
    candidates = defaultdict(set)
    try:
        async with async_session_factory.begin() as session:
            await session.execute(text("SET TRANSACTION READ ONLY"))
            if await session.scalar(text("SELECT current_database()")) != TEST_DB:
                raise RuntimeError("Для привязок требуется локальная тестовая PostgreSQL")
            rows = await session.execute(
                select(Client.id, Client.moysklad_id, Client.business_type)
                .where(Client.registration_status == "active", Client.moysklad_id.is_not(None))
            )
            for client_id, agent_id, raw_business in rows:
                if client_id in excluded_ids:
                    continue
                business = business_aliases.get(catalog_words(raw_business or ""))
                candidates[strict_uuid(agent_id)].add(business)
    finally:
        await engine.dispose()
    links = {agent_id: next(iter(businesses)) for agent_id, businesses in candidates.items()
             if len(businesses) == 1 and None not in businesses}
    print(f"Привязанных контрагентов с однозначным видом бизнеса: {len(links)} из {len(candidates)}")
    return links


async def fetch_segment_sales(links, catalog, start: datetime, end: datetime):
    from app.integrations.moysklad.purchase_history import (
        fetch_counterparty_documents, reference_identity, strict_uuid,
    )
    from app.services.purchase_history_service import parse_moment, parse_positive_quantity

    segments = defaultdict(SegmentSales)
    for index, (agent_id, business) in enumerate(sorted(links.items()), 1):
        docs = await fetch_counterparty_documents(agent_id, start, end, max_documents_per_type=2000)
        seen_docs = set()
        for raw in docs:
            document_id = strict_uuid(raw.payload.get("id"))
            key = raw.kind, document_id
            if key in seen_docs or not start <= parse_moment(raw.payload.get("moment")) < end:
                raise ValueError("В истории контрагента обнаружен дубль или документ вне периода")
            seen_docs.add(key)
            seen_positions = set()
            for position in raw.positions:
                position_id = strict_uuid(position.get("id"))
                if position_id in seen_positions:
                    raise ValueError("В истории контрагента обнаружен дубль позиции документа")
                seen_positions.add(position_id)
                _, item_id = reference_identity(position.get("assortment"), expected_types=GOODS_TYPES + ("service",))
                if item_id not in catalog:
                    continue
                quantity = parse_positive_quantity(position.get("quantity"))
                stats = segments[business, item_id]
                if raw.kind == "demand":
                    stats.sold += quantity
                    stats.buyers.add(agent_id)
                    stats.documents.add(document_id)
                else:
                    stats.returned += quantity
        if index % 10 == 0 or index == len(links):
            print(f"Обработано контрагентов: {index} из {len(links)}", flush=True)
    return segments


def export_rows(catalog, sales, segments, coverage, start, end, *, include_unsold: bool):
    from app.integrations.moysklad.catalog_sales import SalesQuantity

    def row(scope, business, item, sold, returned, linked="", buyers="", documents=""):
        fields = (scope, business, start.isoformat(sep=" "), end.isoformat(sep=" "),
                  item.item_id, item.kind, item.parent_id, item.name, item.group, item.article, item.unit,
                  {True: "да", False: "нет", None: ""}[item.archived],
                  sold, returned, sold - returned, linked, buyers, documents)
        return tuple(
            format(value, "f").replace(".", ",") if isinstance(value, Decimal) else
            "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
            for value in fields
        )

    zero = SalesQuantity()
    for item in sorted(catalog.values(), key=lambda entry: (entry.name.casefold(), entry.item_id)):
        qty = sales.get(item.item_id, zero)
        if include_unsold or qty.sold > 0:
            yield row("Все продажи", "", item, qty.sold, qty.returned)
    for (business, item_id), stats in sorted(segments.items()):
        if include_unsold or stats.sold > 0:
            yield row("Отгрузки по виду бизнеса", business, catalog[item_id], stats.sold, stats.returned,
                      coverage[business], len(stats.buyers), len(stats.documents))


def write_csv(output: Path, rows) -> int:
    pending = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=output.parent,
                                delete=False) as stream:
            pending = Path(stream.name)
            writer = csv.writer(stream, delimiter=";")
            writer.writerow(HEADERS)
            count = 0
            for values in rows:
                writer.writerow(values)
                count += 1
        pending.replace(output)
        return count
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


async def run(args) -> None:
    from app.core.time import MSK
    from app.integrations.moysklad.catalog_sales import fetch_catalog_sales
    from app.integrations.moysklad.client import close_moysklad_http_client

    end = datetime.combine(datetime.now(MSK).date(), time.min)
    start = end - timedelta(days=args.days)
    print(f"Период МСК: {start:%d.%m.%Y} — {end:%d.%m.%Y} (не включая конечную дату)", flush=True)
    try:
        catalog = await fetch_catalog()
        sales = await fetch_catalog_sales(start, end - timedelta(seconds=1))
        matched = len(catalog.keys() & sales.keys())
        if sales and not matched:
            raise RuntimeError("Ни один UUID из отчёта продаж не найден в товарном каталоге")
        print(f"Товарных позиций: {len(catalog)}. Продаж по UUID сопоставлено: {matched} из {len(sales)} строк.")
        print("Несопоставленные строки могут включать услуги или позиции, которых уже нет в справочнике.")
        catalog_size = len(catalog)
        catalog = exclude_nonworking_group(catalog)
        print(f"Исключено позиций из группы «{EXCLUDED_GROUP}»: {catalog_size - len(catalog)}")
        links = await read_business_links(set(args.exclude_client_id)) if args.by_business else {}
        coverage = Counter(links.values())
        if args.by_business and not links:
            print("Нет подходящих привязок. Будет выгружен только общий срез продаж.")
        for business, count in sorted(coverage.items()):
            print(f"  {business}: {count} привязанных контрагентов")
        segments = await fetch_segment_sales(links, catalog, start, end)
    finally:
        await close_moysklad_http_client()
    rows = export_rows(catalog, sales, segments, coverage, start, end, include_unsold=args.include_unsold)
    count = write_csv(args.output, rows)
    print(f"Записано строк: {count}. Файл: {args.output.resolve()}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30, metavar="ДНИ", help="Полных дней до сегодня по МСК")
    parser.add_argument("--output", type=Path, default=Path("ecz_catalog_sales_keywords.csv"))
    parser.add_argument("--include-unsold", action="store_true", help="Включить позиции без продаж в общий срез")
    parser.add_argument("--by-business", action="store_true", help="Добавить отгрузки привязанных клиентов по сегментам")
    parser.add_argument("--exclude-client-id", type=int, action="append", default=[],
                        help="ID тестовой записи из clients.id для исключения. Можно указать несколько раз.")
    args = parser.parse_args()
    if not 1 <= args.days <= 365:
        parser.error("--days должен быть от 1 до 365")
    if args.exclude_client_id and not args.by_business:
        parser.error("--exclude-client-id требует --by-business")
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Запустите выгрузку отдельным процессом")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME=TEST_DB, DB_ECHO="false")

    import httpx
    from sqlalchemy.exc import SQLAlchemyError

    try:
        asyncio.run(run(args))
    except httpx.HTTPStatusError as exc:
        print(f"Ошибка выгрузки: МойСклад вернул HTTP {exc.response.status_code}. Проверьте токен и права.",
              file=sys.stderr)
        return 1
    except httpx.RequestError:
        print("Ошибка выгрузки: не удалось подключиться к API МоегоСклада.", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print("Ошибка выгрузки: проверьте подключение к локальной тестовой PostgreSQL.", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, KeyError, csv.Error) as exc:
        print(f"Ошибка выгрузки: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
