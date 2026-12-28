"""Bot-scoped Telegram photo IDs captured after an existing product card is sent."""
from collections import OrderedDict
from app.services import production_image_reader
from app.integrations.product_image_store import (
    forget_photo_id, has_image_record, photo_id, remember_photo_id,
)

MAX_PHOTOS = 2048
_photos: OrderedDict[str, str] = OrderedDict()


def remember_photo(item_id: str, message) -> None:
    if production_image_reader.enabled():
        return None
    photos = getattr(message, "photo", None)
    if not photos:
        return
    file_id = getattr(photos[-1], "file_id", None)
    if not file_id:
        return
    _photos[item_id] = file_id
    try:
        remember_photo_id(item_id, file_id)
    except (OSError, ValueError):
        pass  # Карточка уже доставлена; файл-индекс не должен прервать ответ пользователю.
    _photos.move_to_end(item_id)
    while len(_photos) > MAX_PHOTOS:
        _photos.popitem(last=False)


def get_photo_id(item_id: str) -> str | None:
    if production_image_reader.enabled():
        return None
    if has_image_record(item_id):
        return photo_id(item_id)
    return _photos.get(item_id)


def forget_photos(item_ids) -> None:
    if production_image_reader.enabled():
        return None
    for item_id in item_ids:
        _photos.pop(item_id, None)
        try:
            forget_photo_id(item_id)
        except (OSError, ValueError):
            pass
