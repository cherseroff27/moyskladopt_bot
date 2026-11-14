"""Сравнение подборок ЕЦЗ с правилами приоритета для разных видов бизнеса."""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import os
import re
import shutil
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen
from uuid import UUID

from app.services.business_model_examples import BUSINESSES

MODEL_URL = (
    "https://huggingface.co/Xenova/multilingual-e5-small/resolve/"
    "761b726dd34fb83930e26aab4e9ac3899aa1fa78/"
)
MODEL_FILES = {
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
    "onnx/model_quantized.onnx": "f80102d3f2a1229f387d3c81909990d8945513e347b0eab049f7de3c6f98c193",
}
TEST_DB = "moyskladopt_bot_test_db"
CONTEXT_WEIGHT = 0.35
EXCLUDED_GROUP = "НЕ РАБОЧИЕ ТОВАРЫ".casefold()
REVIEW_COLUMNS = ("Вид бизнеса", "UUID товара", "Подходит (да/нет/спорно)", "Комментарий")
FAMILY_PATTERNS = {
    "Кофейня": (re.compile(r"^(?:сб )?стакан\w* (?:бум|бумажн)\w*\b"),),
    "Кондитерская": (re.compile(r"^(?:крем\s*(?:чиз|сыр)|сыр творожн\w*)\b"),),
    "Фастфуд": (re.compile(r"^котлет\w*\b"), re.compile(r"\bсоус\b.*\bбарбекю\b")),
    "Ресторан": (re.compile(r"\b(?:barilla|барилла|спагетти|тальятелле|фетучинни|лазанья|баветте)\b"),),
}
COOKING_OIL = re.compile(
    r"\b(?:масло (?:оливков\w*|растительн\w*|подсолнеч\w*|фритюр\w*)|"
    r"(?:оливков\w*|растительн\w*|подсолнеч\w*|фритюр\w*) масло|"
    r"масло для (?:фритюр\w*|жарк\w*))\b"
)
INDIVIDUAL_CREAM = re.compile(r"\bпоштуч\w*\b|\b1\s*шт\b")
# Позиция ЕЦЗ для продажи напитка собственного приготовления.
PREPARED_DRINK_NAME = ("кофе", "американо", "эспрессо", "стакан")

async def read_inputs():
    if "app.core.config" in sys.modules or "app.db.database" in sys.modules:
        raise RuntimeError("Запустите предпросмотр отдельным процессом")
    os.environ.update(DB_HOST="localhost", DB_PORT="55432", DB_NAME=TEST_DB)
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.time import MSK
    from app.db.database import async_session_factory, engine
    from app.integrations.moysklad.catalog_groups import fetch_catalog_groups
    from app.integrations.moysklad.catalog_sales import fetch_catalog_sales
    from app.services.purchase_profile_service import load_catalog

    try:
        async with async_session_factory.begin() as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            if await session.scalar(text("SELECT current_database()")) != TEST_DB:
                raise RuntimeError("Предпросмотр разрешён только в тестовой PostgreSQL")
            catalog, stamps = await load_catalog(session)
    except SQLAlchemyError as exc:
        raise RuntimeError(
            "Не удалось прочитать локальную тестовую PostgreSQL. Проверьте Docker, настройки .env и таблицы каталога."
        ) from exc
    finally:
        await engine.dispose()

    if not any(item.stocks for item in catalog.values()):
        raise RuntimeError("В тестовой БД нет каталога со складскими данными. Сначала обновите остатки.")
    end = datetime.now(MSK).replace(microsecond=0)
    start = end - timedelta(days=30)
    print(f"Продажи МСК: {start:%d.%m.%Y %H:%M:%S} — {end:%d.%m.%Y %H:%M:%S}")
    sales = await fetch_catalog_sales(start, end)
    print(f"UUID в отчётах продаж: {len(sales)}, совпали с каталогом: {len(sales.keys() & catalog.keys())}")
    if sales and not sales.keys() & catalog.keys():
        raise RuntimeError("Ни один UUID из отчётов продаж не совпал с локальным каталогом")
    groups = await fetch_catalog_groups()
    current_ids = {item_id for item_id, item in catalog.items() if item.stocks}
    group_count = sum(bool(groups.get(item_id)) for item_id in current_ids)
    print(f"Товарная группа заполнена: {group_count} из {len(current_ids)} позиций текущего каталога")
    if not group_count:
        raise RuntimeError("У товаров из локального каталога не найдено ни одной группы в отчёте МоегоСклада")
    return catalog, stamps, sales, groups


def file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def model_files(directory: Path) -> None:
    for filename, checksum in MODEL_FILES.items():
        target = directory / filename
        if target.is_file() and file_hash(target) == checksum:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        print(f"Загрузка модели: {filename}", flush=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as partial:
            pending = Path(partial.name)
        try:
            with urlopen(MODEL_URL + filename, timeout=60) as response, pending.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if file_hash(pending) != checksum:
                raise RuntimeError(f"Контрольная сумма файла модели не совпала: {filename}")
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)


def embed(directory: Path, texts: list[str]):
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise RuntimeError("Установите зависимости: python -m pip install numpy onnxruntime tokenizers") from exc

    model_files(directory)
    tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=128)
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    session = ort.InferenceSession(
        str(directory / "onnx/model_quantized.onnx"), sess_options=options, providers=["CPUExecutionProvider"],
    )
    vectors = []
    for offset in range(0, len(texts), 32):
        batch = tokenizer.encode_batch(["query: " + text for text in texts[offset:offset + 32]])
        mask = np.asarray([row.attention_mask for row in batch], dtype=np.int64)
        hidden, = session.run(["last_hidden_state"], {
            "input_ids": np.asarray([row.ids for row in batch], dtype=np.int64),
            "attention_mask": mask,
            "token_type_ids": np.asarray([row.type_ids for row in batch], dtype=np.int64),
        })
        pooled = (hidden * mask[..., None]).sum(axis=1) / mask.sum(axis=1, keepdims=True)
        vectors.append(pooled / np.linalg.norm(pooled, axis=1, keepdims=True).clip(min=1e-12))
        if offset + 32 < len(texts) and (offset + 32) % 256 == 0:
            print(f"Обработано текстов: {offset + 32} из {len(texts)}", flush=True)
    return np.concatenate(vectors)


def scores_by_product(products, product_vectors, positives, negatives):
    scores = (product_vectors @ positives.T).max(axis=1)
    scores -= (product_vectors @ negatives.T).max(axis=1)
    return {product.item_id: float(score) for product, score in zip(products, scores)}


def ranked_products(products, scores):
    return sorted(products, key=lambda product: (
        not any(qty > 0 for qty in product.stocks.values()),
        -scores[product.item_id], product.name.casefold(), product.item_id,
    ))


def comparisons(catalog, groups: dict[str, str], directory: Path, limit: int):
    from app.services.business_catalog import categories_for_business
    from app.services.purchase_profile_service import business_recommendations

    # Отсутствие строки остатка отличается от подтверждённого нуля.
    products = [product for product in catalog.values() if product.stocks]
    if not products:
        raise RuntimeError("В тестовой БД нет каталога со складскими данными. Сначала обновите остатки.")
    anchors = [example for positive, negative in BUSINESSES.values() for example in (*positive, *negative)]
    grouped_products = [product for product in products if groups.get(product.item_id)]
    with_group = [
        f"Товарная группа: {groups[product.item_id][-200:]}\n{product.name}"
        for product in grouped_products
    ]
    anchor_end = len(products) + len(anchors)
    vectors = embed(directory, [product.name for product in products] + anchors + with_group)
    product_vectors = vectors[:len(products)]
    examples = vectors[len(products):anchor_end]
    context_vectors = vectors[anchor_end:]
    print(f"Товаров со складскими данными: {len(products)} из {len(catalog)}")
    offset = 0
    for business, (positive, negative) in BUSINESSES.items():
        split = offset + len(positive)
        end = split + len(negative)
        positives, negatives = examples[offset:split], examples[split:end]
        offset = end
        name_scores = scores_by_product(products, product_vectors, positives, negatives)
        context_scores = scores_by_product(grouped_products, context_vectors, positives, negatives)
        blended_scores = name_scores.copy()
        for item_id, score in context_scores.items():
            baseline = name_scores[item_id]
            blended_scores[item_id] = baseline + CONTEXT_WEIGHT * (score - baseline)
        rules = business_recommendations(catalog, categories_for_business(business), set(), limit)
        yield (business, [entry.product for entry in rules],
               ranked_products(products, name_scores), ranked_products(products, blended_scores),
               name_scores, blended_scores)


def read_review(path: Path | None) -> dict[tuple[str, str], tuple[str, str, str]]:
    if path is None:
        return {}
    labels = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter=";")
        if not set(REVIEW_COLUMNS).issubset(reader.fieldnames or ()):
            raise ValueError("В файле ручной проверки отсутствуют необходимые столбцы")
        for row in reader:
            if None in row or any(row[column] is None for column in REVIEW_COLUMNS):
                raise ValueError(f"Неверное число столбцов в строке {reader.line_num}")
            business, item_id, label, comment = (row[column] for column in REVIEW_COLUMNS)
            key = business.strip(), str(UUID(item_id.strip()))
            label = label.strip().casefold()
            if key in labels or label not in ("", "да", "нет", "спорно"):
                raise ValueError(f"Дубль товара для вида бизнеса или неверная отметка в строке {reader.line_num}")
            labels[key] = label, comment, row.get("Товар") or ""
    return labels


def sales_status(product, quantity, new_items: set[str], group: str) -> str:
    from app.services.business_catalog import catalog_words

    if any(" ".join(part.split()).casefold() == EXCLUDED_GROUP for part in group.split("/")):
        return "Группа «НЕ РАБОЧИЕ ТОВАРЫ»"
    if product is None or not product.stocks:
        return "Нет актуальных складских данных"
    if catalog_words(product.name) == PREPARED_DRINK_NAME:
        return "Напиток собственного приготовления"
    if quantity.net > 0:
        return "Есть чистые продажи"
    if product.item_id in new_items and any(stock > 0 for stock in product.stocks.values()):
        return "Подтверждённая новинка в наличии"
    return "Нет чистых продаж"


def diversified(business: str, ranking, eligible: set[str], limit: int):
    from app.services.business_catalog import catalog_words

    result = []
    capped = set()
    family_counts = Counter()
    patterns = FAMILY_PATTERNS.get(business, ())
    for product in ranking:
        if product.item_id not in eligible:
            continue
        title = " ".join(catalog_words(product.name)) if patterns else ""
        family = next((pattern for pattern in patterns if pattern.search(title)), None)
        if family is not None:
            if family_counts[family] == 2:
                capped.add(product.item_id)
                continue
            family_counts[family] += 1
        result.append(product)
        if len(result) == limit:
            break
    return result, capped


def priority_reason(business: str, name: str, group: str) -> str:
    from app.services.business_catalog import catalog_words

    words = catalog_words(name)
    title = " ".join(words)
    if business == "Кофейня":
        # Папка для фритюра сама по себе недостаточна: название должно указывать на масло.
        is_frying_oil = "масло" in words and any(
            word.startswith("фрит") for word in catalog_words(group)
        )
        if COOKING_OIL.search(title) or is_frying_oil:
            return "Масло для готовки или фритюра"
    if (business == "Кондитерская" and words and words[0] == "сливки"
            and any(word.startswith("порц") for word in words)
            and INDIVIDUAL_CREAM.search(title)):
        return "Поштучные порционные сливки"
    return ""


def csv_text(value: str) -> str:
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value


def write_review(catalog, sales, groups, directory: Path, limit: int, output: Path, labels, new_items) -> None:
    from app.integrations.moysklad.catalog_sales import SalesQuantity

    zero_sales = SalesQuantity()
    statuses = {
        item_id: sales_status(product, sales.get(item_id, zero_sales), new_items, groups.get(item_id, ""))
        for item_id, product in catalog.items()
    }
    eligible = {item_id for item_id, status in statuses.items()
                if status in ("Есть чистые продажи", "Подтверждённая новинка в наличии")}
    print("Допуск по продажам и новизне: " + ", ".join(
        f"{reason} — {count}" for reason, count in Counter(statuses.values()).items()
    ))
    rows = []
    for business, rules, name_ranking, group_ranking, name_scores, group_scores in comparisons(
        catalog, groups, directory, limit,
    ):
        baseline, _ = diversified(business, name_ranking, eligible, limit)
        with_groups, _ = diversified(business, group_ranking, eligible, limit)
        reasons = {product.item_id: priority_reason(business, product.name, groups.get(product.item_id, ""))
                   for product in group_ranking}
        # Сначала наличие, затем применимость к бизнесу, затем исходный порядок модели.
        priority_ranking = sorted(group_ranking, key=lambda product: (
            not any(stock > 0 for stock in product.stocks.values()),
            bool(reasons[product.item_id]),
        ))
        selected, capped = diversified(business, priority_ranking, eligible, limit)
        rule_ranks = {product.item_id: rank for rank, product in enumerate(rules, 1)}
        model_ranks = {product.item_id: rank for rank, product in enumerate(name_ranking[:limit], 1)}
        baseline_ranks = {product.item_id: rank for rank, product in enumerate(baseline, 1)}
        group_ranks = {product.item_id: rank for rank, product in enumerate(with_groups, 1)}
        selected_ranks = {product.item_id: rank for rank, product in enumerate(selected, 1)}
        changed = selected_ranks.keys() - group_ranks.keys()
        print(f"\n{business}: {len(selected)} товаров в топе, после правил добавилось — {len(changed)}")
        reviewed = [item_id for segment, item_id in labels if segment == business]
        for item_id in dict.fromkeys((
            *selected_ranks, *group_ranks, *baseline_ranks, *model_ranks, *rule_ranks, *reviewed,
        )):
            product = catalog.get(item_id)
            quantity = sales.get(item_id, zero_sales)
            status = statuses.get(item_id, "Нет в локальном каталоге")
            label, comment, previous_name = labels.get((business, item_id), ("", "", ""))
            stocks = product.stocks if product else {}
            scores = [f"{values[item_id]:.4f}".replace(".", ",") if item_id in values else ""
                      for values in (name_scores, group_scores)]
            if item_id in selected_ranks:
                selection = "В подборке"
            elif item_id in capped:
                selection = "Ограничение повторов"
            elif item_id in eligible:
                selection = "За пределами топа"
            else:
                selection = status
            rows.append((
                business, item_id, csv_text(product.name if product else previous_name),
                csv_text(groups.get(item_id, "")), rule_ranks.get(item_id), model_ranks.get(item_id),
                baseline_ranks.get(item_id), group_ranks.get(item_id), selected_ranks.get(item_id),
                reasons.get(item_id, ""), *scores, stocks.get("main"),
                stocks.get("sample"), *(format(value, "f").replace(".", ",")
                                       for value in (quantity.sold, quantity.returned, quantity.net)),
                status, selection, label, csv_text(comment),
            ))
    # Отчёт появляется только после успешной загрузки и расчёта.
    pending = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="", dir=output.parent,
                                delete=False) as stream:
            pending = Path(stream.name)
            writer = csv.writer(stream, delimiter=";")
            writer.writerow(("Вид бизнеса", "UUID товара", "Товар", "Товарная группа МойСклад",
                             "Место по правилам", "Место по модели",
                             "Место с продажами, без группы", "Место с продажами и группой",
                             "Место после правил приоритета", "Причина понижения приоритета",
                             "Оценка по названию", "Оценка с группой", "Основной склад", "Образцовый",
                             "Продано за 30 дней", "Возвраты за 30 дней", "Чистые продажи за 30 дней",
                             "Допуск по продажам и новизне", "Результат отбора", *REVIEW_COLUMNS[2:]))
            writer.writerows(rows)
        pending.replace(output)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    print(f"\nОтчёт: {output.resolve()}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1–50")
    parser.add_argument("--output", type=Path, default=Path("ecz_model_review_businesses.csv"))
    parser.add_argument("--review", type=Path, help="Предыдущий CSV с ручными отметками")
    parser.add_argument("--new-item", type=UUID, action="append", default=[],
                        help="UUID подтверждённой новинки для этого прогона. Можно указать несколько раз.")
    parser.add_argument("--model-dir", type=Path, default=Path.home() / ".cache" / "ecz" / "multilingual-e5-small")
    args = parser.parse_args()
    try:
        if args.review and (args.review.resolve() == args.output.resolve()
                            or args.output.exists() and args.review.samefile(args.output)):
            raise ValueError("Файл результата должен отличаться от файла ручной проверки")
        labels = read_review(args.review)
        catalog, stamps, sales, groups = asyncio.run(read_inputs())
        from app.core.time import MSK
        for warehouse, stamp in sorted(stamps.items()):
            print(f"Снимок {warehouse}: {stamp.astimezone(MSK):%d.%m.%Y %H:%M} МСК")
        write_review(catalog, sales, groups, args.model_dir, args.limit, args.output, labels,
                     {str(item_id) for item_id in args.new_item})
    except (OSError, ValueError, RuntimeError, csv.Error) as exc:
        print(f"Не удалось сформировать отчёт: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
