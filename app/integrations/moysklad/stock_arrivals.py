"""Чтение приёмок на Основной и перемещений с Основного на Образцовый."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.integrations.moysklad.purchase_history import API_ROOT, _pages, reference_identity, strict_uuid
from app.services.purchase_history_service import parse_moment, parse_positive_quantity


@dataclass(frozen=True)
class ArrivalItem:
    item_id: str
    kind: str
    name: str | None
    quantity: Decimal


@dataclass(frozen=True)
class ArrivalDocument:
    kind: str
    document_id: str
    number: str
    moment: datetime
    warehouse_code: str
    items: tuple[ArrivalItem, ...]
    skipped_services: int


def _label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def _arrival_positions(positions: list[dict]) -> tuple[tuple[ArrivalItem, ...], int]:
    seen: set[str] = set()
    grouped: dict[tuple[str, str], ArrivalItem] = {}
    skipped_services = 0
    for row in positions:
        position_id = strict_uuid(row.get("id"))
        if position_id in seen:
            raise ValueError("API вернул одну позицию документа дважды")
        seen.add(position_id)
        assortment = row.get("assortment")
        kind, item_id = reference_identity(
            assortment, expected_types=("product", "variant", "bundle", "consignment", "service"),
        )
        if kind == "service":
            skipped_services += 1
            continue
        quantity = parse_positive_quantity(row.get("quantity"))
        previous = grouped.get((kind, item_id))
        name = _label(assortment.get("name")) or (previous.name if previous else None)
        grouped[kind, item_id] = ArrivalItem(
            item_id, kind, name, quantity + previous.quantity if previous else quantity,
        )
    return tuple(grouped.values()), skipped_services


async def fetch_stock_arrivals(
    main_id: str, sample_id: str, start: datetime, end: datetime, *, max_documents: int = 300,
) -> list[ArrivalDocument]:
    """Возвращает полный предпросмотр за период МСК. Запросы выполняются только на чтение."""
    main_id, sample_id = strict_uuid(main_id), strict_uuid(sample_id)
    if main_id == sample_id or start >= end or not 1 <= max_documents <= 2000:
        raise ValueError("Проверьте склады, период и лимит документов")
    params = {"filter": f"moment>={start:%Y-%m-%d %H:%M:%S};moment<{end:%Y-%m-%d %H:%M:%S};isDeleted=false",
              "order": "moment,desc"}
    result = []
    for kind in ("supply", "move"):
        path = f"{API_ROOT}/{kind}"
        rows = await _pages(path, params, max_rows=max_documents, page_size=100)
        seen: set[str] = set()
        for row in rows:
            document_id = strict_uuid(row.get("id"))
            if document_id in seen:
                raise ValueError(f"API вернул один документ {kind} дважды")
            seen.add(document_id)
            if row.get("applicable") is not True or row.get("deleted"):
                continue
            moment = parse_moment(row.get("moment"))
            if not start <= moment < end:
                raise ValueError(f"API вернул документ {kind} вне запрошенного периода")
            target_field = "store" if kind == "supply" else "targetStore"
            _, target = reference_identity(row.get(target_field), expected_types=("store",))
            if kind == "supply":
                if target != main_id:
                    continue
                code = "main"
            else:
                _, source = reference_identity(row.get("sourceStore"), expected_types=("store",))
                if (source, target) != (main_id, sample_id):
                    continue
                code = "sample"
            positions = await _pages(f"{path}/{document_id}/positions", {"expand": "assortment"},
                                     max_rows=2000, page_size=100)
            items, skipped_services = _arrival_positions(positions)
            result.append(ArrivalDocument(kind, document_id, _label(row.get("name")) or document_id,
                                          moment, code, items, skipped_services))
    return sorted(result, key=lambda doc: (doc.moment, doc.kind, doc.document_id), reverse=True)
