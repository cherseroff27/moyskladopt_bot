"""Production image volume. Single writer; immutable blobs and atomic item manifests.

No settings, database, network, or Telegram imports. Readers must validate hashes
and retry after a concurrent manifest change. Never delete on an ambiguous API result.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
from uuid import UUID

ROOT = Path("/var/lib/ecz-images")
MARKER = ".volume-v1"
MARKER_VALUE = "ecz-image-cache-v1\n"
MAX_IMAGE = 10 * 1024**2
MAX_GALLERY = 20
MAX_GALLERY_BYTES = 50 * 1024**2
MAX_STATE = 65536
DISK_RESERVE = 2 * 1024**3
DIGEST = re.compile(r"[0-9a-f]{64}")
BLOB = re.compile(r"[0-9a-f]{64}\.(?:jpg|png|webp)")
PART = re.compile(r"\.partial-[A-Za-z0-9_-]+")
TIMES = ("checked_at", "retry_at", "published_at", "publish_retry_at")


class CacheError(RuntimeError):
    """Fixed diagnostic only."""


class QuotaError(CacheError):
    pass


def item_key(value):
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError()
        return value
    except (ValueError, TypeError) as exc:
        raise CacheError("Некорректный идентификатор товара") from exc


def empty_state():
    return {"version": 1, "gallery": None, "checked_at": 0, "retry_at": 0,
            "published_digest": None, "published_at": 0, "publish_retry_at": 0}


def valid_digest(value):
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def check_state(state):
    if (not isinstance(state, dict) or set(state) != set(empty_state()) or type(state["version"]) is not int or state["version"] != 1
            or any(type(state[k]) not in (int, float) or not math.isfinite(state[k])
                   or state[k] < 0 for k in TIMES)):
        raise CacheError("Неверная структура манифеста фото")
    if state["published_digest"] is not None and not valid_digest(state["published_digest"]):
        raise CacheError("Некорректный SHA-256 опубликованной миниатюры")
    rows = state["gallery"]
    if rows is None:
        if state["checked_at"] != 0 or state["published_digest"] is not None:
            raise CacheError("Неизвестная коллекция содержит подтверждённое состояние")
        return state
    if not isinstance(rows, list) or len(rows) > MAX_GALLERY or state["checked_at"] <= 0:
        raise CacheError("Некорректный состав галереи")
    size = 0
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"sha256", "ext", "size"}
                or not valid_digest(row["sha256"]) or row["ext"] not in ("jpg", "png", "webp")
                or type(row["size"]) is not int or not 1 <= row["size"] <= MAX_IMAGE):
            raise CacheError("Некорректная запись оригинала")
        size += row["size"]
    if size > MAX_GALLERY_BYTES:
        raise CacheError("Превышен размер галереи")
    return state


def filename(row):
    return f"{row['sha256']}.{row['ext']}"


def first_digest(state):
    return state["gallery"][0]["sha256"] if state["gallery"] else None


def original_extension(data):
    """Recognize permitted signatures, not untrusted HTTP MIME/filenames.

    This is not a decoder: fetch_gallery must decode before committing.
    """
    if not isinstance(data, bytes):
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def image_row(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_IMAGE:
        raise CacheError("Недопустимый размер оригинала")
    ext = original_extension(data)
    if not ext:
        raise CacheError("Недопустимый формат оригинала")
    return {"sha256": hashlib.sha256(data).hexdigest(), "ext": ext, "size": len(data)}


def sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def writer_lock(root):
    # Only called in the Linux container, not on the Windows host.
    import fcntl
    fd = os.open(root / ".writer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CacheError("Другой image-worker уже владеет томом") from exc
        yield


class Cache:
    def __init__(self, root, max_bytes, *, disk_reserve=DISK_RESERVE):
        self.root = Path(root)
        self.items = self.root / "items"
        if self.root.is_symlink() or self.items.is_symlink() or not self.root.is_dir():
            raise CacheError("Некорректный путь кэша")
        self.max_bytes = max_bytes
        self.disk_reserve = disk_reserve
        self.bytes = self.measure()

    def measure(self):
        total = 0
        for base, dirs, files in os.walk(self.root, followlinks=False):
            for name in dirs + files:
                path = Path(base) / name
                if path.is_symlink():
                    raise CacheError("Символическая ссылка в кэше запрещена")
            for name in files:
                path = Path(base) / name
                if not path.is_file():
                    raise CacheError("Недопустимый объект в кэше")
                try:
                    total += path.stat().st_size
                except FileNotFoundError:
                    # An atomic rename can race a read-only status check.
                    continue
        return total

    def directory(self, item):
        path = self.items / item_key(item)
        if path.is_symlink():
            raise CacheError("Недопустимый каталог товара")
        return path

    def state(self, item):
        path = self.directory(item) / "manifest.json"
        if path.is_symlink():
            raise CacheError("Недопустимый манифест товара")
        try:
            with path.open("rb") as file:
                data = file.read(MAX_STATE + 1)
        except FileNotFoundError:
            return empty_state()
        if len(data) > MAX_STATE:
            raise CacheError("Слишком большой манифест фото")
        try:
            return check_state(json.loads(data))
        except (ValueError, UnicodeError) as exc:
            raise CacheError("Повреждён манифест фото") from exc

    def atomic(self, path, data):
        if path.is_symlink():
            raise CacheError("Недопустимый файл кэша")
        # Count the temporary duplicate until rename; leave free space on the VPS.
        # Small reserve for manifests/retry/status records when blobs fill quota.
        reserve = min(16 * 1024**2, max(16384, self.max_bytes // 100)) if BLOB.fullmatch(path.name) else 0
        if self.bytes + len(data) > self.max_bytes - reserve:
            raise QuotaError("Достигнут лимит объёма кэша")
        if shutil.disk_usage(self.root).free < self.disk_reserve + len(data):
            raise QuotaError("Недостаточно свободного места на диске VPS")
        path.parent.mkdir(parents=True, exist_ok=True)
        old_size = path.stat().st_size if path.exists() else 0
        fd, tmp = tempfile.mkstemp(prefix=".partial-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(tmp, path)
            self.bytes += len(data) - old_size
            sync_dir(path.parent)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def json_write(self, path, data):
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
        if len(encoded) > MAX_STATE:
            raise CacheError("Слишком большой JSON кэша")
        self.atomic(path, encoded)

    def save_state(self, item, state):
        self.json_write(self.directory(item) / "manifest.json", check_state(state))

    def complete_files(self, item, state):
        """Cheap integrity check for scheduling; actual reads verify SHA-256."""
        if state["gallery"] is None:
            return False
        for row in state["gallery"]:
            path = self.directory(item) / filename(row)
            try:
                if path.is_symlink() or not path.is_file() or path.stat().st_size != row["size"]:
                    return False
            except OSError:
                return False
        return True

    def read_blob(self, item, row):
        path = self.directory(item) / filename(row)
        if path.is_symlink():
            raise CacheError("Недопустимый файл оригинала")
        try:
            with path.open("rb") as file:
                data = file.read(MAX_IMAGE + 1)
        except FileNotFoundError as exc:
            raise CacheError("Оригинал отсутствует в кэше") from exc
        if len(data) != row["size"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise CacheError("Оригинал в кэше не прошёл SHA-256")
        return data

    def collect(self, item):
        directory = self.directory(item)
        if not directory.exists():
            return
        state = self.state(item)  # Fail closed if damaged; do not delete any blob.
        keep = {filename(row) for row in state["gallery"] or []}
        for path in directory.iterdir():
            if path.name in keep or not (BLOB.fullmatch(path.name) or PART.fullmatch(path.name)):
                continue
            if path.is_symlink() or not path.is_file():
                raise CacheError("Недопустимый объект в каталоге товара")
            size = path.stat().st_size
            path.unlink()
            self.bytes -= size
        sync_dir(directory)

    def recover(self):
        # Remove only our own orphan blobs/temporary files, never unknown files
        # or referenced originals. A valid old manifest wins after a crash.
        if self.items.exists():
            for directory in self.items.iterdir():
                if not directory.is_dir() or directory.is_symlink():
                    raise CacheError("Недопустимый объект в каталоге кэша")
                item_key(directory.name)
                self.collect(directory.name)
        for path in self.root.iterdir():
            if PART.fullmatch(path.name) and not path.is_symlink() and path.is_file():
                self.bytes -= path.stat().st_size
                path.unlink()
        self.bytes = self.measure()

    def commit_gallery(self, item, originals, now):
        # Caller has fully downloaded and decoded the entire gallery before
        # touching the manifest. Reuse verified blobs, not URLs or filenames.
        if len(originals) > MAX_GALLERY or sum(map(len, originals)) > MAX_GALLERY_BYTES:
            raise CacheError("Превышен размер галереи")
        old = self.state(item)
        rows = [image_row(data) for data in originals]
        try:
            for data, row in zip(originals, rows):
                path = self.directory(item) / filename(row)
                try:
                    self.read_blob(item, row)
                except CacheError:
                    self.atomic(path, data)
            self.save_state(item, {**old, "gallery": rows, "checked_at": now, "retry_at": 0,
                                   "publish_retry_at": 0 if first_digest(old) != (rows[0]["sha256"] if rows else None)
                                   else old["publish_retry_at"]})
        finally:
            # If a write failed, the old manifest still references the old set.
            self.collect(item)
        return old["gallery"] != rows

    def status(self, payload):
        self.json_write(self.root / "status.json", payload)
