"""Ручная классификация. Пишущие операции атомарны; commit выполняет вызывающий слой.

actor_id поступает от доверенного CLI или проверенной сервером сессии сотрудника.
Сам по себе переданный браузером Telegram ID не является авторизацией (этап C2).
"""
from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
from datetime import datetime, timezone
from itertools import islice
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.business_types import ASSIGNABLE_BUSINESS_TYPES
from app.core.config import settings
from app.core.security import is_admin
from app.models.product_classification import (
    ClassificationBusinessType as Business, ClassificationProduct as Product,
    ProductBusinessAssignment as Assignment, ProductClassificationHistory as History,
    ProductClassificationState as State,
)
from app.services.stock_subscription_service import escape_like

STATUSES = frozenset({"new", "classified", "none", "deferred"})
GOODS_TYPES = frozenset({"product", "variant", "bundle"})
EXCLUDED_GROUP = "не рабочие товары"


class ClassificationAccessError(PermissionError):
    pass


class ClassificationConflict(ValueError):
    pass


def require_classification_admin(actor_id: int) -> None:
    if type(actor_id) is not int or not 0 < actor_id < 2**63 or not (
        is_admin(actor_id) or actor_id in settings.classification_staff
    ):
        raise ClassificationAccessError("Классификация доступна только назначенным сотрудникам")


def require_global_reset_admin(actor_id: int) -> None:
    if type(actor_id) is not int or not 0 < actor_id < 2**63 or not is_admin(actor_id):
        raise ClassificationAccessError("Полный сброс доступен только администратору бота")


def _uuid(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("Некорректный UUID товара или группы") from exc


def _label(value, limit, *, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ValueError("Ожидалось текстовое поле")
    value = " ".join(value.split())
    if len(value) > limit or any(ord(c) < 32 for c in value) or (required and not value):
        raise ValueError("Недопустимая длина или формат текстового поля")
    return value or None


@dataclass(frozen=True)
class CatalogProduct:
    item_id: str
    name: str
    assortment_type: str = "product"
    article: str | None = None
    group_id: str | None = None
    group_path: str = ""
    archived: bool = False


@dataclass(frozen=True)
class ClassificationView:
    item_id: str
    name: str
    article: str | None
    assortment_type: str
    group_id: str | None
    group_path: str
    archived: bool
    is_working: bool
    in_catalog: bool
    status: str
    version: int
    business_codes: tuple[str, ...]
    updated_by: int | None
    note: str | None
    updated_at: datetime


def normalize_product(item: CatalogProduct) -> dict:
    if not isinstance(item, CatalogProduct) or item.assortment_type not in GOODS_TYPES or type(item.archived) is not bool:
        raise ValueError("Некорректные метаданные товара")
    path = _label(item.group_path, 2048) or ""
    path = " / ".join(part.strip() for part in path.split("/") if part.strip())
    return dict(item_id=_uuid(item.item_id), name=_label(item.name, 512, required=True),
                assortment_type=item.assortment_type, article=_label(item.article, 150),
                group_id=_uuid(item.group_id) if item.group_id is not None else None,
                group_path=path, archived=item.archived,
                is_working=all(part.strip().casefold() != EXCLUDED_GROUP for part in path.split("/")))


async def import_catalog(session: AsyncSession, actor_id: int, products) -> int:
    """Полный проверенный снимок: отсутствующие товары скрываются, разметка сохраняется."""
    require_classification_admin(actor_id)
    try:
        rows = [normalize_product(item) for item in islice(products, 50001)]
    except TypeError as exc:
        raise ValueError("Ожидался снимок товарного каталога") from exc
    if not 1 <= len(rows) <= 50000 or len({r['item_id'] for r in rows}) != len(rows):
        raise ValueError("Каталог должен содержать 1–50000 товаров без повторов UUID")
    now = datetime.now(timezone.utc)
    async with session.begin_nested():
        await session.execute(update(Product).values(in_catalog=False))
        rows.sort(key=lambda row: row['item_id'])
        for offset in range(0, len(rows), 500):
            batch = [dict(row, in_catalog=True, last_seen_at=now) for row in rows[offset:offset + 500]]
            statement = insert(Product).values(batch)
            await session.execute(statement.on_conflict_do_update(
                index_elements=[Product.item_id],
                set_={key: getattr(statement.excluded, key) for key in batch[0] if key != 'item_id'},
            ))
            await session.execute(insert(State).values([{'item_id': row['item_id']} for row in batch])
                                  .on_conflict_do_nothing(index_elements=[State.item_id]))
    return len(rows)


def _query():
    return (select(Product, State, Assignment.business_code)
            .join(State, State.item_id == Product.item_id)
            .outerjoin(Assignment, Assignment.item_id == State.item_id)
            .execution_options(populate_existing=True))


def _views(rows) -> tuple[ClassificationView, ...]:
    groups = {}
    for product, state, code in rows:
        if product.item_id not in groups:
            groups[product.item_id] = (product, state, [])
        if code is not None:
            groups[product.item_id][2].append('confectionery_production' if code == 'confectionery' else code)
    return tuple(ClassificationView(
        product.item_id, product.name, product.article, product.assortment_type,
        product.group_id, product.group_path, product.archived, product.is_working, product.in_catalog,
        state.status, state.version, tuple(sorted(set(codes))), state.updated_by, state.note, state.updated_at,
    ) for product, state, codes in groups.values())


async def _get(session, item_id):
    rows = (await session.execute(_query().where(Product.item_id == item_id)
                                  .order_by(Assignment.business_code))).all()
    result = _views(rows)
    if not result:
        raise ValueError("Товар не найден в каталоге классификации. Сначала импортируйте каталог")
    return result[0]


async def get_classification(session: AsyncSession, actor_id: int, item_id: str) -> ClassificationView:
    require_classification_admin(actor_id)
    return await _get(session, _uuid(item_id))


def _working_catalog_conditions():
    """Один и тот же рабочий ассортимент для очереди и счётчиков."""
    return [Product.in_catalog.is_(True), Product.is_working.is_(True), Product.archived.is_(False)]


async def classification_summary(session: AsyncSession, actor_id: int) -> dict:
    require_classification_admin(actor_id)
    rows = (await session.execute(
        select(State.status, func.count()).select_from(Product)
        .join(State, State.item_id == Product.item_id)
        .where(*_working_catalog_conditions()).group_by(State.status)
    )).all()
    counts = dict.fromkeys(sorted(STATUSES), 0)
    for status, count in rows:
        counts[status] = count
    return {"total": sum(counts.values()), "counts": counts}


async def list_classifications(session: AsyncSession, actor_id: int, *, status: str | None = 'new',
                               query: str | None = None, limit: int = 20, offset: int = 0):
    require_classification_admin(actor_id)
    if status is not None and (not isinstance(status, str) or status not in STATUSES):
        raise ValueError("Неизвестный статус классификации")
    if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 100000:
        raise ValueError("Недопустимые параметры страницы")
    conditions = _working_catalog_conditions()
    if status is not None:
        conditions.append(State.status == status)
    if query is not None:
        value = _label(query, 80, required=True)
        pattern = '%' + escape_like(value) + '%'
        conditions.append(or_(Product.name.ilike(pattern, escape='!'), Product.article.ilike(pattern, escape='!')))
    ids = (select(Product.item_id).join(State, State.item_id == Product.item_id).where(*conditions)
           .order_by(Product.name, Product.item_id).offset(offset).limit(limit))
    rows = (await session.execute(_query().where(Product.item_id.in_(ids))
                                  .order_by(Product.name, Product.item_id, Assignment.business_code))).all()
    return _views(rows)


async def list_business_types(session: AsyncSession, actor_id: int):
    require_classification_admin(actor_id)
    rows = (await session.scalars(select(Business).order_by(Business.code))).all()
    return tuple({'code': row.code, 'name': row.name, 'assignable': row.assignable} for row in rows)


def classification_change(status, business_codes, expected_version, note):
    if not isinstance(status, str) or status not in STATUSES or type(expected_version) is not int or not 0 <= expected_version < 2**31 - 1:
        raise ValueError("Некорректный статус или версия классификации")
    if not isinstance(business_codes, (tuple, list, set, frozenset)):
        raise ValueError("Виды бизнеса должны быть списком кодов")
    codes = tuple(business_codes)
    if len(codes) > len(ASSIGNABLE_BUSINESS_TYPES) or any(not isinstance(code, str) or code not in ASSIGNABLE_BUSINESS_TYPES for code in codes):
        raise ValueError("Неизвестный вид бизнеса; «Другое» не является назначаемой специализацией")
    codes = tuple(sorted(set(codes)))
    if (status == 'classified') != bool(codes):
        raise ValueError("Для «размечен» нужен хотя бы один вид бизнеса; остальные статусы не содержат назначений")
    return codes, _label(note, 500)


def _snapshot(view):
    return dict(status=view.status, version=view.version, business_codes=list(view.business_codes), note=view.note)


async def set_classification(session: AsyncSession, actor_id: int, item_id: str, *, status: str,
                              expected_version: int, business_codes=(), note: str | None = None) -> ClassificationView:
    require_classification_admin(actor_id)
    item_id = _uuid(item_id)
    codes, note = classification_change(status, business_codes, expected_version, note)
    async with session.begin_nested():
        # Импорт метаданных использует тот же товарный ряд: допуск не меняется посреди записи.
        product = await session.scalar(select(Product).where(Product.item_id == item_id).with_for_update()
                                       .execution_options(populate_existing=True))
        if product is None:
            raise ValueError("Товар отсутствует в каталоге классификации")
        if product.archived or not product.is_working or not product.in_catalog:
            raise ValueError("Товар исключён из рабочего ассортимента")
        before = await _get(session, item_id)
        if before.version != expected_version:
            raise ClassificationConflict("Товар уже изменён другим сотрудником. Загрузите карточку заново")
        if (before.status, before.business_codes, before.note) == (status, codes, note):
            return before
        if codes:
            available = set((await session.scalars(select(Business.code).where(
                Business.code.in_(codes), Business.assignable.is_(True)))).all())
            if available != set(codes):
                raise ValueError("Один из видов бизнеса недоступен для назначения")
        changed = await session.scalar(update(State).where(State.item_id == item_id, State.version == expected_version)
                                       .values(status=status, version=expected_version + 1, note=note,
                                               updated_by=actor_id, updated_at=func.now())
                                       .returning(State.item_id).execution_options(synchronize_session=False))
        if changed is None:
            raise ClassificationConflict("Версия товара изменилась. Загрузите карточку заново")
        await session.execute(delete(Assignment).where(Assignment.item_id == item_id))
        if codes:
            await session.execute(insert(Assignment).values([{'item_id': item_id, 'business_code': code} for code in codes]))
        session.add(History(item_id=item_id, version=expected_version + 1, actor_telegram_id=actor_id,
                            before_data=_snapshot(before), after_data=dict(status=status, version=expected_version + 1,
                                                                         business_codes=list(codes), note=note)))
        await session.flush()
        return await _get(session, item_id)


BATCH_LIMIT = 100


def _batch_form(items, action, business_codes):
    if not isinstance(action, str) or action not in {"add", "none", "deferred"}:
        raise ValueError("Неизвестное групповое действие")
    if not isinstance(items, list) or not 1 <= len(items) <= BATCH_LIMIT:
        raise ValueError(f"Выберите от 1 до {BATCH_LIMIT} товаров")
    status = "classified" if action == "add" else action
    codes, _ = classification_change(status, business_codes, 0, None)
    versions = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"item_id", "version"}:
            raise ValueError("Некорректная карточка в группе")
        item_id = _uuid(item["item_id"])
        version = item["version"]
        if item_id in versions or type(version) is not int or not 0 <= version < 2**31 - 1:
            raise ValueError("Повтор товара или некорректная версия в группе")
        versions[item_id] = version
    return versions, status, codes


async def batch_classify(session: AsyncSession, actor_id: int, *, items, action, business_codes) -> dict:
    """Общая транзакция, исходные версии, неизменные заметки; корзины только добавляются."""
    require_classification_admin(actor_id)
    versions, status, codes = _batch_form(items, action, business_codes)
    ids = sorted(versions)
    async with session.begin_nested():
        # Единый порядок блокировок, как у глобального сброса и импорта.
        locked = (await session.scalars(select(Product.item_id).where(Product.item_id.in_(ids))
                                        .order_by(Product.item_id).with_for_update(of=Product))).all()
        if set(locked) != set(ids):
            raise ClassificationConflict("Товары изменились или удалены. Выберите группу заново")
        views = {view.item_id: view for view in _views((await session.execute(
            _query().where(Product.item_id.in_(ids)).order_by(Product.item_id, Assignment.business_code)
        )).all())}
        planned = []
        for item_id in ids:
            before = views.get(item_id)
            if (before is None or before.version != versions[item_id] or not before.in_catalog
                    or not before.is_working or before.archived):
                raise ClassificationConflict("Группа устарела. Ни один товар не изменён; выберите группу заново")
            if action != "add" and (before.status == "classified" or before.business_codes):
                raise ValueError("Групповое действие не удаляет существующие корзины. Измените размеченный товар отдельно")
            combined = tuple(sorted(set(before.business_codes) | set(codes))) if action == "add" else ()
            planned.append((before, combined))
        changed = 0
        for before, combined in planned:
            after = await set_classification(session, actor_id, before.item_id, status=status,
                                             expected_version=before.version, business_codes=combined, note=before.note)
            changed += int(after.version != before.version)
    return {"selected": len(ids), "changed": changed, "unchanged": len(ids) - changed}


async def classification_history(session: AsyncSession, actor_id: int, item_id: str, *, limit: int = 100):
    require_classification_admin(actor_id)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("Недопустимый размер истории")
    rows = (await session.scalars(select(History).where(History.item_id == _uuid(item_id))
                                  .order_by(History.version.desc()).limit(limit))).all()
    return tuple(dict(version=row.version, actor_telegram_id=row.actor_telegram_id, created_at=row.created_at,
                      before=deepcopy(row.before_data), after=deepcopy(row.after_data)) for row in rows)


def _needs_reset(view: ClassificationView) -> bool:
    return view.status != 'new' or bool(view.business_codes) or view.note is not None


async def reset_preview(session: AsyncSession, actor_id: int) -> dict:
    require_global_reset_admin(actor_id)
    rows = (await session.execute(_query().order_by(Product.item_id, Assignment.business_code))).all()
    views = _views(rows)
    return {'products': len(views), 'changed': sum(_needs_reset(view) for view in views)}


async def reset_all_classifications(session: AsyncSession, actor_id: int, *, expected_changed: int) -> dict:
    """Одна транзакция: блокировка, сверка числа, очищение и история каждой правки."""
    require_global_reset_admin(actor_id)
    if type(expected_changed) is not int or expected_changed < 0:
        raise ValueError('Некорректное число товаров для сброса')
    async with session.begin_nested():
        # Та же блокировка Product, что у импорта и одиночной правки.
        await session.execute(select(Product.item_id).order_by(Product.item_id).with_for_update(of=Product))
        rows = (await session.execute(_query().order_by(Product.item_id, Assignment.business_code))).all()
        views = _views(rows)
        changed = [view for view in views if _needs_reset(view)]
        if len(changed) != expected_changed:
            raise ClassificationConflict('Количество изменённых товаров изменилось. Обновите сводку сброса')
        for offset in range(0, len(changed), 250):
            batch = changed[offset:offset + 250]
            ids = [view.item_id for view in batch]
            await session.execute(delete(Assignment).where(Assignment.item_id.in_(ids)))
            for view in batch:
                await session.execute(update(State).where(State.item_id == view.item_id, State.version == view.version)
                                      .values(status='new', version=view.version + 1, note=None,
                                              updated_by=actor_id, updated_at=func.now()))
            await session.execute(insert(History).values([
                dict(item_id=view.item_id, version=view.version + 1, actor_telegram_id=actor_id,
                     before_data=_snapshot(view),
                     after_data=dict(status='new', version=view.version + 1, business_codes=[],
                                     note=None, action='global_reset'))
                for view in batch
            ]))
    return {'products': len(views), 'reset': len(changed)}
