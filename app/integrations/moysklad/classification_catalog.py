"""Полный GET-снимок ассортимента для классификации, без продаж и записи в МойСклад."""
from dataclasses import replace
from uuid import UUID

from app.integrations.moysklad.catalog_groups import group_path
from app.integrations.moysklad.client import close_moysklad_http_client
from app.integrations.moysklad.purchase_history import _pages, reference_identity
from app.services.product_classification_service import CatalogProduct, GOODS_TYPES, normalize_product

ROOT = '/api/remap/1.2/entity'
CATALOG_LIMIT = 20000  # Полный снимок в пределах проверенного общего пагинатора.


def _reference(value, types):
    return reference_identity(value, expected_types=types)[1] if value is not None else None


async def fetch_classification_catalog() -> tuple[CatalogProduct, ...]:
    try:
        rows = await _pages(ROOT + '/assortment', {'filter': 'archived=true;archived=false', 'groupBy': 'variant'},
                            max_rows=CATALOG_LIMIT, page_size=1000)
        prepared = {}
        need_folders = False
        for row in rows:
            kind = (row.get('meta') or {}).get('type')
            if kind in {'service', 'consignment'}:
                continue
            if kind not in GOODS_TYPES:
                raise ValueError('Неизвестный тип позиции в ассортименте')
            item_id = str(UUID(row['id']))
            if item_id in prepared:
                raise ValueError('Повтор UUID в ассортименте')
            path = row.get('pathName') or ''
            if not isinstance(path, str):
                raise ValueError('Некорректный путь товарной группы')
            folder_id = _reference(row.get('productFolder'), ('productfolder',))
            parent_id = _reference(row.get('product'), ('product',)) if kind == 'variant' else None
            if kind == 'variant' and parent_id is None:
                raise ValueError('Модификация без ссылки на родительский товар')
            archived = row.get('archived')
            if archived is not None and type(archived) is not bool:
                raise ValueError('Некорректная архивность товара')
            need_folders |= bool(folder_id and not path.strip())
            prepared[item_id] = (CatalogProduct(item_id, row['name'], kind, row.get('article'), folder_id, path),
                                 archived, parent_id)
        if not prepared:
            raise ValueError('МойСклад вернул пустой товарный каталог')
        folders = {}
        if need_folders:
            for folder in await _pages(ROOT + '/productfolder', {}, max_rows=CATALOG_LIMIT, page_size=1000):
                folder_id = str(UUID(folder['id']))
                if folder_id in folders:
                    raise ValueError('Повтор UUID товарной группы')
                folders[folder_id] = group_path(folder)
        result = {}

        def resolve(item_id):
            if item_id in result:
                return result[item_id]
            if item_id not in prepared:
                raise ValueError('Родитель модификации отсутствует в полном снимке каталога')
            item, archived, parent_id = prepared[item_id]
            if parent_id in prepared and prepared[parent_id][0].assortment_type != 'product':
                raise ValueError('Некорректный родитель модификации')
            parent = resolve(parent_id) if parent_id else None
            path = item.group_path.strip() or folders.get(item.group_id, '')
            if item.group_id and not path:
                raise ValueError('Не удалось определить путь товарной группы')
            if parent:
                path = path or parent.group_path
                archived = True if parent.archived else (archived if archived is not None else parent.archived)
                item = replace(item, group_id=item.group_id or parent.group_id)
            if type(archived) is not bool:
                raise ValueError('В снимке нет подтверждённой архивности товара')
            item = replace(item, group_path=path, archived=archived)
            normalize_product(item)
            result[item_id] = item
            return item

        for item_id in prepared:
            resolve(item_id)
        return tuple(result.values())
    finally:
        await close_moysklad_http_client()
