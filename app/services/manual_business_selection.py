"""Клиентская подборка только из опубликованных ручных назначений."""
from datetime import datetime
from random import SystemRandom

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.business_types import BUSINESS_TYPES
from app.models.client import Client
from app.models.product_classification import (
    ClassificationProduct, ProductBusinessAssignment, ProductClassificationState,
)
from app.services.purchase_profile_service import (
    CatalogItem, PurchaseProfile, PurchaseProfileAccessError, Recommendation, load_catalog,
)

_RANDOM = SystemRandom()
_LEGACY_LABELS = {
    "Кондитерская": "confectionery_production",
    "confectionery": "confectionery_production",
    "Кондитеры": "confectioners",
    "Фаст-фуд": "fastfood",
    "Магазин продуктов": "grocery",
}


def business_code(value: str | None) -> str | None:
    normalized = " ".join((value or "").casefold().replace("ё", "е").split())
    for code, label in (*BUSINESS_TYPES.items(), *_LEGACY_LABELS.items()):
        if normalized in (code.casefold(), label.casefold().replace("ё", "е")):
            return _LEGACY_LABELS.get(code, code)
    return None


async def load_manual_business_profile(
    session: AsyncSession, client_id: int, *, limit: int = 20,
    selected_ids: tuple[str, ...] | None = None,
    candidate_ids: set[str] | None = None,
    catalog_snapshot: tuple[dict[str, CatalogItem], dict[str, datetime]] | None = None,
) -> PurchaseProfile:
    """При новом открытии выбираем случайные товары; страницы читают сохранённый набор.

    Повторная проверка назначения нужна, чтобы удалённая разметка исчезала даже
    из ранее открытой подборки. Нулевые остатки допускаются и честно показываются.
    """
    if not 1 <= limit <= 50:
        raise ValueError("Лимит товаров должен составлять 1–50")
    client = await session.get(Client, client_id)
    if client is None or client.registration_status != "active":
        raise PurchaseProfileAccessError("Подборка доступна только активному клиенту")
    code = business_code(client.business_type)
    catalog, stamps = await load_catalog(session) if catalog_snapshot is None else catalog_snapshot
    eligible = []
    if code and code != "other" and (candidate_ids is None or candidate_ids):
        codes = (code, "confectionery") if code == "confectionery_production" else (code,)
        query = (select(ClassificationProduct.item_id)
                 .join(ProductClassificationState, ProductClassificationState.item_id == ClassificationProduct.item_id)
                 .join(ProductBusinessAssignment, ProductBusinessAssignment.item_id == ClassificationProduct.item_id)
                 .where(ProductBusinessAssignment.business_code.in_(codes),
                        ProductClassificationState.status == "classified",
                        ClassificationProduct.in_catalog.is_(True),
                        ClassificationProduct.is_working.is_(True),
                        ClassificationProduct.archived.is_(False)))
        if candidate_ids is not None:
            query = query.where(ClassificationProduct.item_id.in_(candidate_ids))
        eligible = list(set((await session.scalars(query)).all()) & catalog.keys())
    if selected_ids is None:
        _RANDOM.shuffle(eligible)
        chosen = eligible[:limit]
    else:
        allowed = set(eligible)
        chosen = [item_id for item_id in selected_ids[:limit] if item_id in allowed]
    recommendations = tuple(Recommendation(catalog[item_id], "Подобран вручную для вашего вида бизнеса", "business")
                            for item_id in chosen)
    return PurchaseProfile(client.business_type, "business", "manual", None, (), 0,
                           (BUSINESS_TYPES[code],) if code in BUSINESS_TYPES and code != "other" else (),
                           (), recommendations, catalog, stamps)
