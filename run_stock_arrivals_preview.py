"""Предпросмотр приёмок на Основной и перемещений на Образцовый 2 ФЕНИКС."""
import argparse
import asyncio
from datetime import datetime, timedelta

import httpx

from run_stock_worker import MAIN_STORE_ID, SAMPLE_STORE_ID


def _amount(number) -> str:
    return format(number.normalize(), "f").replace(".", ",")


async def run(args: argparse.Namespace) -> None:
    from app.integrations.moysklad.client import close_moysklad_http_client
    from app.integrations.moysklad.stock import fetch_full_stock
    from app.integrations.moysklad.stock_arrivals import fetch_stock_arrivals
    from app.integrations.moysklad.stock_warehouse import (
        EXPECTED_STORE_NAMES, fetch_stores, fetch_balanced_warehouse_snapshot, validate_store_mapping,
    )
    from app.services.purchase_history_service import MSK

    end = datetime.now(MSK).replace(microsecond=0, tzinfo=None) + timedelta(seconds=1)
    start = end - timedelta(days=args.days)
    try:
        mapping = validate_store_mapping(await fetch_stores(), {"main": MAIN_STORE_ID, "sample": SAMPLE_STORE_ID})
        print(f"[ARRIVALS] Период МСК: {start:%d.%m.%Y %H:%M:%S} — {end:%d.%m.%Y %H:%M:%S} (конец исключён)")
        documents = await fetch_stock_arrivals(mapping["main"], mapping["sample"], start, end,
                                               max_documents=args.max_documents)
        available = {}
        catalog = {}
        if args.with_stock and documents:
            full, quantities, _ = await fetch_balanced_warehouse_snapshot(mapping, await fetch_full_stock())
            catalog = {row.moysklad_id: row.name for row in full}
            available = {(row.moysklad_id, row.warehouse_code): row.free_on_hand
                         for row in quantities}
        for kind, label, code in (("supply", "Приёмка", "main"), ("move", "Перемещение", "sample")):
            group = [doc for doc in documents if doc.kind == kind]
            print(f"[ARRIVALS] {label} · {EXPECTED_STORE_NAMES[code]} · документов: {len(group)}")
            for doc in group[:args.limit]:
                print(f"  №{doc.number} · {doc.moment:%d.%m.%Y %H:%M} МСК · {len(doc.items)} товарных позиций")
                print(f"    UUID документа: {doc.document_id}")
                for item in doc.items[:args.items_per_doc]:
                    name = item.name or catalog.get(item.item_id) or item.item_id
                    output = f"    {name} — по документу {_amount(item.quantity)} ед. учёта"
                    if item.kind == "consignment":
                        output += " · партия, требуется сопоставление с товаром"
                    if args.with_stock and item.kind != "consignment":
                        if item.item_id in catalog:
                            quantity = available.get((item.item_id, code))
                            output += f" · свободно сейчас: {_amount(quantity) if quantity is not None else '0'} ед. учёта"
                        else:
                            output += " · позиция не сопоставилась с отчётом остатков"
                    print(output)
                if len(doc.items) > args.items_per_doc:
                    print(f"    Скрыто по лимиту вывода: {len(doc.items) - args.items_per_doc}")
                if doc.skipped_services:
                    print(f"    Строк услуг пропущено: {doc.skipped_services}")
            if len(group) > args.limit:
                print(f"  Документов скрыто по лимиту вывода: {len(group) - args.limit}")
        print("[ARRIVALS] Предпросмотр завершён. Записи в БД и отправки в Telegram не было.")
    finally:
        await close_moysklad_http_client()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=7, choices=range(1, 32), metavar="1–31")
    parser.add_argument("--limit", type=int, default=5, choices=range(1, 31), metavar="1–30",
                        help="Печатать до N документов каждого типа")
    parser.add_argument("--items-per-doc", type=int, default=5, choices=range(1, 101), metavar="1–100")
    parser.add_argument("--max-documents", type=int, default=300, choices=range(1, 2001), metavar="1–2000",
                        help="Лимит чтения документов каждого типа до фильтрации складов")
    parser.add_argument("--with-stock", action="store_true", help="Сверить с текущим отчётом остатков")
    try:
        asyncio.run(run(parser.parse_args()))
    except httpx.HTTPStatusError as exc:
        print(f"[ARRIVALS] МойСклад вернул HTTP {exc.response.status_code} для {exc.request.url.path}. "
              "Проверьте права токена на чтение документов и складов.")
        return 1
    except (ValueError, RuntimeError, httpx.RequestError) as exc:
        print(f"[ARRIVALS] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
