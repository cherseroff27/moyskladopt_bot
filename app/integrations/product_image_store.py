"""Локальные оригиналы фото и Telegram file_id по товару и учётной записи."""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from uuid import UUID

from app.core.config import settings
from app.services import production_image_reader
from app.integrations.moysklad.product_images import ProductImage, MAX_IMAGE_BYTES

ROOT = Path(__file__).resolve().parents[2] / "runtime" / "product_images"
REFRESH_SECONDS = 24 * 3600


def _paths(item_id: str) -> tuple[Path, Path]:
    item_id = str(UUID(item_id))
    token = settings.moysklad_token
    if not token:
        raise ValueError("Нет токена МойСклад для локальных фото")
    directory = ROOT / hashlib.sha256(token.encode()).hexdigest()[:20]
    return directory, directory / f"{item_id}.json"


def _read(item_id: str) -> dict:
    try:
        _, path = _paths(item_id)
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def due(item_id: str, now: float | None = None) -> bool:
    info = _read(item_id)
    checked = info.get("checked_at")
    current = time.time() if now is None else now
    retry = info.get("retry_at", 0)
    if isinstance(retry, (int, float)) and current < retry:
        return False
    return (info.get("gallery_complete") is not True or not isinstance(checked, (int, float))
            or current - checked >= REFRESH_SECONDS)


def refresh_priority(item_id: str) -> float:
    checked = _read(item_id).get("checked_at")
    return float(checked) if isinstance(checked, (int, float)) else 0.0


def known_empty(item_id: str) -> bool:
    info = _read(item_id)
    return info.get("gallery_complete") is True and info.get("gallery") == []


def image_digest(item_id: str) -> str | None:
    info = _read(item_id)
    digest = info.get("sha256")
    if info.get("image_file") and isinstance(digest, str) and len(digest) == 64:
        if all(ch in "0123456789abcdef" for ch in digest):
            return digest
    return None


def upload_due(item_id: str, now: float | None = None) -> bool:
    retry = _read(item_id).get("telegram_retry_at", 0)
    return (time.time() if now is None else now) >= (retry if isinstance(retry, (int, float)) else 0)


def defer(item_id: str, *, upload: bool = False, seconds: int = 3600) -> None:
    info = _read(item_id)
    if upload:
        info["telegram_retry_at"] = time.time() + seconds
    else:
        info["retry_at"] = time.time() + seconds
    _save_meta(item_id, info)


def _atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.partial")
    try:
        temporary.write_bytes(content)
        for attempt in range(5):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


def _save_meta(item_id: str, data: dict) -> None:
    _, path = _paths(item_id)
    _atomic(path, json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def read_image(item_id: str) -> ProductImage | None:
    info = _read(item_id)
    filename = info.get("image_file")
    digest = info.get("sha256")
    if not isinstance(filename, str) or not isinstance(digest, str):
        return None
    directory, _ = _paths(item_id)
    # Имя проверяется заново: содержимое JSON не должно задавать произвольный путь.
    if not filename.startswith(str(UUID(item_id)) + ".") or "/" in filename or "\\" in filename:
        return None
    try:
        path = directory / filename
        if path.stat().st_size > MAX_IMAGE_BYTES:
            return None
        content = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(content).hexdigest() != digest:
        return None
    return ProductImage(content, "product." + path.suffix.lstrip("."))


def gallery_count(item_id: str) -> int:
    if production_image_reader.enabled():
        return len(production_image_reader.gallery_info(item_id)["photos"])
    info = _read(item_id)
    rows = info.get("gallery")
    return len(rows) if isinstance(rows, list) else int(bool(info.get("image_file")))


def read_gallery(item_id: str) -> tuple[ProductImage, ...]:
    if production_image_reader.enabled():
        return tuple(ProductImage(photo.content, photo.filename)
                     for photo in production_image_reader.telegram_gallery(item_id))
    info = _read(item_id)
    rows = info.get("gallery")
    if not isinstance(rows, list):
        image = read_image(item_id)
        return (image,) if image else ()
    directory, _ = _paths(item_id)
    result = []
    for row in rows:
        if not isinstance(row, dict):
            return ()
        filename, digest = row.get("filename"), row.get("sha256")
        if (not isinstance(filename, str) or not isinstance(digest, str)
                or not filename.startswith(str(UUID(item_id)) + ".")
                or "/" in filename or "\\" in filename):
            return ()
        try:
            path = directory / filename
            if path.stat().st_size > MAX_IMAGE_BYTES:
                return ()
            content = path.read_bytes()
        except OSError:
            return ()
        if hashlib.sha256(content).hexdigest() != digest:
            return ()
        result.append(ProductImage(content, "product." + path.suffix.lstrip(".")))
    return tuple(result)


def save_image(item_id: str, image: ProductImage | None) -> bool:
    """Ленивая загрузка первого фото не помечает весь альбом как проверенный."""
    return save_gallery(item_id, (image,) if image else (), complete=False)


def save_gallery(item_id: str, images: tuple[ProductImage, ...], *, complete: bool = True) -> bool:
    """Атомарно обновляет все оригиналы; Telegram ID сохраняется при том же первом фото."""
    old = _read(item_id)
    directory, _ = _paths(item_id)
    gallery = []
    for image in images:
        suffix = image.filename.rsplit(".", 1)[-1].lower()
        if suffix not in {"png", "jpg"} or not 1 <= len(image.content) <= MAX_IMAGE_BYTES:
            raise ValueError("Недопустимый формат или размер фото")
        digest = hashlib.sha256(image.content).hexdigest()
        filename = f"{UUID(item_id)}.{digest[:20]}.{suffix}"
        if not (directory / filename).is_file():
            _atomic(directory / filename, image.content)
        gallery.append({"filename": filename, "sha256": digest})
    first = gallery[0] if gallery else {}
    first_changed = old.get("sha256") != first.get("sha256")
    changed = old.get("gallery") != gallery
    _save_meta(item_id, {
        "checked_at": time.time(), "gallery_complete": complete, "gallery": gallery,
        "image_file": first.get("filename"), "sha256": first.get("sha256"),
        "telegram_bot_id": old.get("telegram_bot_id") if not first_changed else None,
        "telegram_file_id": old.get("telegram_file_id") if not first_changed else None,
    })
    keep = {row["filename"] for row in gallery}
    old_files = old.get("gallery") or [{"filename": old.get("image_file")}]
    for row in old_files:
        old_name = row.get("filename") if isinstance(row, dict) else None
        if (not isinstance(old_name, str) or old_name in keep
                or not old_name.startswith(str(UUID(item_id)) + ".")
                or "/" in old_name or "\\" in old_name):
            continue
        try:
            (directory / old_name).unlink(missing_ok=True)
        except OSError:
            pass
    return changed


def photo_id(item_id: str) -> str | None:
    info = _read(item_id)
    token_id = (settings.bot_token or "").split(":", 1)[0]
    if info.get("telegram_bot_id") == token_id and info.get("image_file"):
        value = info.get("telegram_file_id")
        return value if isinstance(value, str) and value else None
    return None


def has_image_record(item_id: str) -> bool:
    return bool(_read(item_id).get("image_file"))


def remember_photo_id(item_id: str, file_id: str) -> None:
    info = _read(item_id)
    if not info.get("image_file") or not file_id:
        return
    info["telegram_bot_id"] = (settings.bot_token or "").split(":", 1)[0]
    info["telegram_file_id"] = file_id
    _save_meta(item_id, info)


def forget_photo_id(item_id: str) -> None:
    info = _read(item_id)
    if info.get("telegram_file_id"):
        info["telegram_file_id"] = None
        info["telegram_bot_id"] = None
        _save_meta(item_id, info)


def thumbnail_publication(item_id: str, base: str) -> dict:
    """Отдельный журнал публикации: не перезаписывает метаданные оригиналов."""
    try:
        directory, _ = _paths(item_id)
        scope = hashlib.sha256(base.encode("utf-8")).hexdigest()
        data = json.loads((directory / "published" / scope / f"{UUID(item_id)}.json").read_text(
            encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def save_thumbnail_publication(item_id: str, base: str, data: dict) -> None:
    directory, _ = _paths(item_id)
    scope = hashlib.sha256(base.encode("utf-8")).hexdigest()
    _atomic(directory / "published" / scope / f"{UUID(item_id)}.json",
            json.dumps(data, sort_keys=True).encode("utf-8"))
