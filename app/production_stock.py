"""D5.2: bounded, GET-only initial stock snapshot and explicit empty-DB bootstrap."""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from decimal import Decimal
import logging
import os
import sys
import time
from urllib.parse import urlsplit

from app.core.warehouse_identity import WAREHOUSE_IDS
from app.production_moysklad import (
    API, ROOT, MoyskladCheckError, get_json, item_id, number, uid, validate_store, validate_token,
)
from app.db.production_safety import ProductionSafetyError

MODE = "ECZ_STOCK_BASELINE_MODE"
PERMIT = "initialize-empty-stock"
PAGE_SIZE = 200
MAX_PAGES = 100
MAX_EXTRA = 10
MAX_RESERVE_ONLY = 10
MAX_CURRENT_ROWS = 1000
ZERO = Decimal(0)
CODES = tuple(WAREHOUSE_IDS)
FORBIDDEN = ("BOT_TOKEN", "ADMIN_TELEGRAM_IDS", "CLASSIFICATION_STAFF_IDS",
             "PRODUCT_THUMBNAIL_UPLOAD_TOKEN", "ECZ_BOT_TOKEN")


class BaselineError(RuntimeError):
    """Only fixed messages/counts safe for production logs."""


@dataclass(frozen=True)
class Product:
    moysklad_id: str
    name: str
    stock: Decimal
    reserve: Decimal
    article: str | None = None

    @property
    def free_on_hand(self):
        return max(ZERO, self.stock - self.reserve)


@dataclass(frozen=True)
class Quantity:
    moysklad_id: str
    warehouse_code: str
    stock: Decimal
    reserve: Decimal

    @property
    def free_on_hand(self):
        return max(ZERO, self.stock - self.reserve)


@dataclass(frozen=True)
class Snapshot:
    products: tuple[Product, ...]
    quantities: tuple[Quantity, ...]
    global_rows: int
    bystore_rows: int
    reconciled: int
    aggregate_only_zero: int
    fetched_at_monotonic: float
    aggregate_only_external_reserve: int = 0


def validate_environment(action, confirmation=None, environ=None):
    environ = os.environ if environ is None else environ
    if environ.get(MODE) != PERMIT or environ.get("ECZ_PRODUCTION_MODE") != "runtime":
        raise BaselineError("Требуется изолированное production-окружение начального снимка")
    if any(environ.get(key) for key in FORBIDDEN):
        raise BaselineError("Telegram, сотрудники и секреты миниатюр запрещены в контейнере снимка")
    if action == "apply":
        if confirmation != PERMIT:
            raise BaselineError("Запись требует явного --confirm initialize-empty-stock")
    elif confirmation is not None:
        raise BaselineError("Подтверждение допустимо только для apply")
    if action in ("preview", "apply"):
        return validate_token(environ.get("MOYSKLAD_TOKEN"))
    if environ.get("MOYSKLAD_TOKEN"):
        raise BaselineError("Для этой операции токен МойСклад не требуется; передайте пустое значение")
    return None


def decimal_value(value):
    number(value)
    out = Decimal(str(value))
    # Numeric(24,6): avoid silent PG rounding/overflow; signed balances are allowed.
    if abs(out) >= Decimal("1e18") or out != out.quantize(Decimal("0.000001")):
        raise BaselineError("Количество вне точности или диапазона базы")
    return out


def product_fields(raw, id_, stock, reserve):
    name, article = raw.get("name"), raw.get("article")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 512:
        raise BaselineError("Некорректное название товара")
    if article is not None and (not isinstance(article, str) or len(article.strip()) > 150):
        raise BaselineError("Некорректный артикул товара")
    return Product(id_, name.strip(), stock, reserve, article.strip() or None if isinstance(article, str) else None)


def ref_id(meta, kind):
    href = meta.get("href") if isinstance(meta, dict) else None
    if not isinstance(href, str):
        raise BaselineError("Отсутствует ссылка на сущность")
    path = urlsplit(href).path.rstrip("/")
    if not path.startswith(f"{ROOT}/entity/{kind}/") or path.count("/") != 6:
        raise BaselineError("Некорректная ссылка на сущность")
    return uid(path.rsplit("/", 1)[-1])


async def pages(client, path, label, params):
    """Required stable total, exact complete pages, unique product UUIDs; no nextHref."""
    rows = []
    seen = set()
    total = None
    for _ in range(MAX_PAGES):
        payload = await get_json(client, path, label, params={**params, "limit": PAGE_SIZE, "offset": len(rows)})
        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            raise BaselineError(f"{label}: нет метаданных полной выдачи")
        size = payload["meta"].get("size")
        batch = payload.get("rows")
        if type(size) is not int or not 1 <= size <= PAGE_SIZE * MAX_PAGES:
            raise BaselineError(f"{label}: недопустимый размер отчёта")
        if total is not None and total != size:
            raise BaselineError(f"{label}: размер изменился во время загрузки")
        total = size
        if not isinstance(batch, list) or len(batch) != min(PAGE_SIZE, total - len(rows)):
            raise BaselineError(f"{label}: неполная страница")
        for raw in batch:
            if not isinstance(raw, dict):
                raise BaselineError(f"{label}: неверная строка")
            id_ = item_id(raw)
            if id_ in seen:
                raise BaselineError(f"{label}: повтор UUID")
            seen.add(id_)
            rows.append(raw)
        print(f"[STOCK BASELINE] {label}: {len(rows)}/{total}", flush=True)
        if len(rows) == total:
            return rows
    raise BaselineError(f"{label}: превышено количество страниц")


async def current_values(client, id_, kind, *, bystore):
    """Filtered compact endpoint; validate every row, never ignore extra UUIDs."""
    if kind not in {"stock", "reserve"}:
        raise BaselineError("Неподдерживаемый тип краткого отчёта")
    id_ = uid(id_)
    report = "bystore" if bystore else "all"
    label = f"Краткий отчёт {report}/{kind}"
    payload = await get_json(
        client, f"{ROOT}/report/stock/{report}/current", label,
        params={"stockType": kind, "filter": f"assortmentId={id_}"},
    )
    if not isinstance(payload, list) or len(payload) > MAX_CURRENT_ROWS:
        raise BaselineError(f"{label}: неверная структура")
    values = {}
    for raw in payload:
        if not isinstance(raw, dict) or uid(raw.get("assortmentId")) != id_ or kind not in raw:
            raise BaselineError(f"{label}: посторонняя или неполная строка")
        if bystore:
            # Unknown or unallocated reserve is NOT proof that the two ECZ stores
            # have zero reserve. A concrete UUID is mandatory.
            key = uid(raw.get("storeId"))
        else:
            if raw.get("storeId") is not None:
                raise BaselineError(f"{label}: склад в общем отчёте")
            key = None
        if key in values:
            raise BaselineError(f"{label}: повтор строки товара/склада")
        values[key] = decimal_value(raw[kind])
    return values


async def confirm_external_reserve(client, product):
    """Allow only the observed reserve-only, non-ECZ-store case.

    The zero physical aggregate alone could hide cancelling signed balances.
    Require absence of *any* nonzero physical row in the independent compact
    by-store report, and positive reserves adding up exactly on external
    stores. Empty stock results represent the observed zero-suppressed
    compact API, corroborated by the detailed aggregate.
    """
    if product.stock != ZERO or product.reserve <= ZERO:
        raise BaselineError("Не подходит для проверки резерва вне ЕЦЗ")
    id_ = product.moysklad_id
    all_stock = await current_values(client, id_, "stock", bystore=False)
    all_reserve = await current_values(client, id_, "reserve", bystore=False)
    by_stock = await current_values(client, id_, "stock", bystore=True)
    by_reserve = await current_values(client, id_, "reserve", bystore=True)
    if any(value != ZERO for value in all_stock.values()) or any(value != ZERO for value in by_stock.values()):
        raise BaselineError("Краткий отчёт не подтвердил нулевой физический остаток")
    if all_reserve.get(None, ZERO) != product.reserve:
        raise BaselineError("Изменился общий резерв в кратком отчёте")
    if (not by_reserve or any(value < ZERO for value in by_reserve.values())
            or sum(by_reserve.values(), ZERO) != product.reserve):
        raise BaselineError("Сумма резервов складов не подтверждена кратким отчётом")
    if any(by_reserve.get(store_id, ZERO) != ZERO for store_id in WAREHOUSE_IDS.values()):
        raise BaselineError("Обнаружен резерв на выбранном складе ЕЦЗ; исключение запрещено")
    return True


async def reconcile(global_rows, bystore_rows, read_item, verify_reserve=None):
    """All physical stores determine aggregate agreement, only chosen stores persist."""
    products = {}
    for raw in global_rows:
        id_ = item_id(raw)
        if id_ in products:
            raise BaselineError("Дублирование общего товара")
        products[id_] = product_fields(raw, id_, decimal_value(raw.get("stock")), decimal_value(raw.get("reserve")))
    if not products or not bystore_rows:
        raise BaselineError("Нельзя принять пустой отчёт")
    by_ids = set()
    selected = []
    seen_codes = set()
    nonzero_mismatches = 0
    extras = []
    stores = {value: key for key, value in WAREHOUSE_IDS.items()}
    for raw in bystore_rows:
        id_ = item_id(raw)
        if id_ in by_ids:
            raise BaselineError("Дублирование товара по складам")
        by_ids.add(id_)
        parts = raw.get("stockByStore")
        if not isinstance(parts, list):
            raise BaselineError("Отсутствует stockByStore")
        stock = reserve = ZERO
        seen_stores = set()
        has_physical = False
        for part in parts:
            if not isinstance(part, dict):
                raise BaselineError("Некорректная складская строка")
            store_id = ref_id(part.get("meta"), "store")
            if store_id in seen_stores:
                raise BaselineError("Дублирование склада у товара")
            seen_stores.add(store_id)
            value = decimal_value(part.get("stock"))
            held = decimal_value(part.get("reserve"))
            stock += value
            reserve += held
            has_physical |= value != 0
            if store_id in stores:
                code = stores[store_id]
                seen_codes.add(code)
                selected.append(Quantity(id_, code, value, held))
        if id_ in products:
            if (stock, reserve) != (products[id_].stock, products[id_].reserve):
                nonzero_mismatches += 1
        else:
            if stock != 0 or reserve != 0 or not has_physical:
                raise BaselineError("Товар вне общего отчёта без подтверждения нулевой суммы")
            extras.append((id_, raw))
    if seen_codes != set(CODES):
        raise BaselineError("Нет ни одной строки одного из двух согласованных складов")
    only_global = set(products) - by_ids
    missing = [products[id_] for id_ in sorted(only_global)
               if products[id_].stock != ZERO or products[id_].reserve != ZERO]
    missing_nonzero = len(missing)
    # No relaxation for arbitrary missing stock, negative reserve, any
    # disagreement between matched rows, or an unbounded batch.
    candidates = all(p.stock == ZERO and p.reserve > ZERO for p in missing)
    if (nonzero_mismatches or
            (missing and (verify_reserve is None or not candidates or missing_nonzero > MAX_RESERVE_ONLY))):
        raise BaselineError(
            f"Отчёты расходятся: разные суммы stock/reserve={nonzero_mismatches}; "
            f"нет складской строки при ненулевом общем остатке/резерве={missing_nonzero}. "
            "Снимок не сохранён; повторить после стабилизации остатков"
        )
    if missing:
        print(f"[STOCK BASELINE] Проверка резервов вне двух складов: 0/{missing_nonzero}", flush=True)
        for index, product in enumerate(missing, 1):
            if await verify_reserve(product) is not True:
                raise BaselineError("Резерв вне двух складов не подтверждён")
            print(f"[STOCK BASELINE] Проверка резервов вне двух складов: {index}/{missing_nonzero}", flush=True)
    if len(extras) > MAX_EXTRA:
        raise BaselineError(f"Слишком много товаров вне общего отчёта: {len(extras)}")
    for id_, raw in extras:
        meta = raw.get("meta")
        kind = meta.get("type") if isinstance(meta, dict) else None
        if kind not in {"product", "variant", "bundle"} or ref_id(meta, kind) != id_:
            raise BaselineError("Неверная карточка товара вне общего отчёта")
        entity = await read_item(kind, id_)
        if not isinstance(entity, dict) or uid(entity.get("id")) != id_ or entity.get("archived") is not False:
            raise BaselineError("Товар вне общего отчёта не подтверждён как действующий")
        products[id_] = product_fields(entity, id_, ZERO, ZERO)
    return Snapshot(tuple(products.values()), tuple(selected), len(global_rows), len(bystore_rows),
                    len(extras), len(only_global) - missing_nonzero, time.monotonic(),
                    aggregate_only_external_reserve=missing_nonzero)


async def fetch_snapshot(client):
    for code, store_id in WAREHOUSE_IDS.items():
        data = await get_json(client, f"{ROOT}/entity/store/{store_id}", f"Склад {code}")
        validate_store(data, code)
    global_rows = await pages(client, f"{ROOT}/report/stock/all", "Общие остатки", {"stockMode": "all"})
    bystore_rows = await pages(client, f"{ROOT}/report/stock/bystore", "Остатки по складам",
                              {"stockMode": "all", "groupBy": "variant"})

    async def read_item(kind, id_):
        return await get_json(client, f"{ROOT}/entity/{kind}/{id_}", "Карточка товара")

    async def verify_reserve(product):
        return await confirm_external_reserve(client, product)

    return await reconcile(global_rows, bystore_rows, read_item, verify_reserve)


async def load_snapshot(token):
    import httpx
    async with httpx.AsyncClient(base_url=API,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json;charset=utf-8"},
            timeout=httpx.Timeout(45.0, connect=10.0), follow_redirects=False, trust_env=False) as client:
        async with asyncio.timeout(240):
            result = await fetch_snapshot(client)
    return result


def describe(snapshot):
    print(f"[STOCK BASELINE] Общий отчёт: {snapshot.global_rows}; по складам: {snapshot.bystore_rows}; "
          f"подтверждено нулевых общих из складского: {snapshot.reconciled}; "
          f"только в общем (stock=reserve=0): {snapshot.aggregate_only_zero}; "
          f"подтверждены только резервы вне двух складов: {snapshot.aggregate_only_external_reserve}", flush=True)
    print(f"[STOCK BASELINE] Товаров в согласованном снимке: {len(snapshot.products)}; "
          f"строк после разворота по двум складам: {2 * len(snapshot.products)}", flush=True)
    for code in CODES:
        positive = sum(q.warehouse_code == code and q.free_on_hand > 0 for q in snapshot.quantities)
        print(f"[STOCK BASELINE] {code}: позиций со свободным остатком > 0: {positive}", flush=True)


def synthetic_snapshot():
    item = "00000000-0000-4000-8000-000000000001"
    return Snapshot((Product(item, "D5.2 synthetic rollback fixture", Decimal(5), Decimal(1)),),
                    (Quantity(item, "main", Decimal(4), Decimal(1)),
                     Quantity(item, "sample", Decimal(1), ZERO)), 1, 1, 0, 0, time.monotonic())


async def run(action, confirmation=None):
    token = validate_environment(action, confirmation)
    from app.core.config import settings
    from app.db.database import engine
    from app.services import production_stock_baseline as db
    try:
        # Settings may also read a local .env. Ensure no external secrets are loaded.
        if any(getattr(settings, key.lower(), None) for key in FORBIDDEN):
            raise BaselineError("В настройках обнаружены запрещённые внешние секреты")
        if action == "verify":
            receipt = await db.read_status(engine, require_empty=False)
            print(f"[STOCK BASELINE] verify: {receipt}; события и очередь пусты", flush=True)
            return
        await db.read_status(engine, require_empty=True)
        print("[STOCK BASELINE] PostgreSQL 18: схема, роль, метка и пустые рабочие таблицы проверены", flush=True)
        if action == "check":
            print("[STOCK BASELINE] OK: только чтение БД; внешние API не использовались", flush=True)
            return
        snapshot = synthetic_snapshot() if action == "rehearse" else await load_snapshot(token)
        describe(snapshot)
        if action == "preview":
            print("[STOCK BASELINE] OK: preview; запись и уведомления не выполнялись", flush=True)
            return
        receipt = await db.write_initial(engine, snapshot, rollback=action == "rehearse")
        if action == "rehearse":
            await db.read_status(engine, require_empty=True)
            print("[STOCK BASELINE] OK: синтетическая запись проверена и полностью отменена; БД пуста", flush=True)
        else:
            print(f"[STOCK BASELINE] COMMIT: {receipt}; складских событий и уведомлений: 0", flush=True)
    finally:
        await engine.dispose()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "rehearse", "preview", "apply", "verify"])
    parser.add_argument("--confirm")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    try:
        asyncio.run(run(args.action, args.confirm))
    except (BaselineError, MoyskladCheckError, ProductionSafetyError) as exc:
        print(f"[STOCK BASELINE] ОШИБКА: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[STOCK BASELINE] ОШИБКА: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
