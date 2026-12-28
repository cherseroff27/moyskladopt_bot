"""Read-only consumers of the D6.2 volume; no DB, HTTP, or writer initialization."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import time

from app.services.production_image_cache import (
    CacheError, ROOT, MARKER, MARKER_VALUE, MAX_STATE, MAX_IMAGE,
    check_state, empty_state, filename, first_digest, item_key,
    original_extension, valid_digest,
)

THUMBNAIL_BASE = "https://service.biznes-zakupki.ru/ecz-thumbnails"
STALE_SECONDS = 15 * 60


def enabled():
    return os.environ.get("ECZ_PRODUCTION_MODE") == "runtime"


@dataclass(frozen=True)
class Photo:
    content: bytes
    filename: str
    digest: str

    @property
    def content_type(self):
        return {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[self.filename.rsplit(".", 1)[1]]


def _read(path, limit):
    # Reject symlinks, special files and oversize objects before read.
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode):
        raise CacheError("Недопустимый файл кэша")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise CacheError("Недопустимый файл кэша")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise CacheError("Превышен размер файла кэша")
    return data


def _root(root):
    root = Path(ROOT if root is None else root)
    if root.is_symlink() or not root.is_dir() or _read(root / MARKER, 64) != MARKER_VALUE.encode():
        raise CacheError("Том фото не подтверждён")
    return root


def _manifest(root, item):
    items = root / "items"
    directory = items / item_key(item)
    for path in (items, directory):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise CacheError("Недопустимый каталог фото")
    try:
        state = check_state(json.loads(_read(directory / "manifest.json", MAX_STATE)))
    except FileNotFoundError:
        state = empty_state()
    return directory, state


def _blob(directory, row):
    data = _read(directory / filename(row), row["size"])
    if (len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha256"]
            or original_extension(data) != row["ext"]):
        raise CacheError("Повреждён оригинал фото")
    return Photo(data, "product." + row["ext"], row["sha256"])


def _present(directory, row):
    info = (directory / filename(row)).lstat()
    return stat.S_ISREG(info.st_mode) and info.st_size == row["size"]


ERRORS = (OSError, ValueError, UnicodeError, CacheError, TypeError, OverflowError, RecursionError)


def gallery_info(item, *, root=None):
    """Metadata only; actual content is hash-verified on read."""
    for _ in range(2):
        try:
            directory, state = _manifest(_root(root), item)
            rows = state["gallery"]
            if rows is None:
                return {"state": "pending", "photos": []}
            if all(_present(directory, row) for row in rows):
                return {"state": "ready" if rows else "empty",
                        "photos": [row["sha256"] for row in rows]}
        except ERRORS:
            continue
    return {"state": "unavailable", "photos": []}


def _originals(item, digest=None, *, first=False, root=None):
    if digest is not None and not valid_digest(digest):
        return ()
    for _ in range(2):
        try:
            base = _root(root)
            directory, state = _manifest(base, item)
            rows = state["gallery"] or []
            chosen = ([row for row in rows if row["sha256"] == digest][:1] if digest is not None
                      else rows[:1] if first else rows)
            result = tuple(_blob(directory, row) for row in chosen)
            # Writer can collect a previous manifest's blobs between reads.
            if _manifest(base, item)[1]["gallery"] == state["gallery"]:
                return result
        except ERRORS:
            continue
    return ()


def read_original(item, digest=None, *, root=None):
    rows = _originals(item, digest, first=True, root=root)
    return rows[0] if rows else None


def _jpeg(photo):
    """Telegram-compatible static JPEG, bounded dimensions; never changes original."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(photo.content)) as source:
            if source.width * source.height > 25_000_000 or getattr(source, "n_frames", 1) != 1:
                return None
            image = ImageOps.exif_transpose(source)
            image.thumbnail((1600, 1600))
            rgba = image.convert("RGBA")
            if min(rgba.size) == 0 or max(rgba.size) > 20 * min(rgba.size):
                return None
            rgb = Image.new("RGB", rgba.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            rgb.save(output, format="JPEG", quality=88)
            data = output.getvalue()
            return Photo(data, "product.jpg", photo.digest) if len(data) <= MAX_IMAGE else None
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def telegram_photo(item, *, root=None):
    photo = read_original(item, root=root)
    return _jpeg(photo) if photo else None


def telegram_gallery(item, *, root=None):
    photos = tuple(_jpeg(photo) for photo in _originals(item, root=root))
    return photos if all(photo is not None for photo in photos) else ()


def published_thumbnail_url(item, *, root=None):
    """Only current first image with acknowledged publication; no network call."""
    for _ in range(2):
        try:
            base = _root(root)
            directory, state = _manifest(base, item)
            digest = first_digest(state)
            if not digest or digest != state["published_digest"]:
                return None
            if _present(directory, state["gallery"][0]) and _manifest(base, item)[1] == state:
                return f"{THUMBNAIL_BASE}/{item_key(item)}/{digest}.jpg"
        except ERRORS:
            continue
    return None


def status_snapshot(*, now=None, root=None):
    """Last persisted cycle, not a process liveness or external HTTP check."""
    unknown = {"status": "unknown", "finished_at": None, "stale": False, "counts": None}
    try:
        status = json.loads(_read(_root(root) / "status.json", MAX_STATE))
        keys = ("catalog", "known", "with_photos", "missing_files", "current",
                "published", "pending", "bytes", "quota")
        if not isinstance(status, dict):
            return unknown
        counts = {key: status.get(key) for key in keys}
        if any(type(n) is not int or not 0 <= n <= 2**53-1 for n in counts.values()):
            return unknown
        c = counts
        if not (c["published"] <= c["with_photos"] <= c["known"] <= c["catalog"]
                and c["current"] <= c["known"] and c["missing_files"] <= c["known"]
                and c["pending"] <= c["known"] and c["quota"] > 0):
            return unknown
        # The writer's "empty" key is overridden by per-cycle statistics.
        c["empty"] = c["known"] - c["with_photos"]
        c["waiting"] = c["catalog"] - c["known"]
        stamp = status.get("finished_at")
        now = time.time() if now is None else now
        if type(stamp) not in (int, float) or not math.isfinite(stamp) or not 0 < stamp <= now + 60:
            return unknown
        if type(status.get("complete")) is not bool:
            return unknown
        state = "ok" if status["complete"] else "error"
        if state == "ok" and (now - stamp > STALE_SECONDS or c["missing_files"] or c["pending"]
                              or c["waiting"] or c["bytes"] > c["quota"]):
            state = "warning"
        return {"status": state, "finished_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                "stale": now - stamp > STALE_SECONDS, "counts": counts}
    except ERRORS:
        return unknown
