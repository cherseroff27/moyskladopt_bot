"""Изолированное хранилище первых миниатюр ЕЦЗ. Не подключается к МойСклад, БД или Telegram."""
from __future__ import annotations

import hmac
import io
import os
import re
import tempfile
from pathlib import Path
from uuid import UUID

from aiohttp import web
from PIL import Image, UnidentifiedImageError

MAX_BYTES = 65536
MAX_EDGE = 160
DIGEST = re.compile(r"[a-f0-9]{64}")
REPLY = {"X-ECZ-Thumbnail-Store": "1", "Cache-Control": "no-store"}


def canonical_id(raw: str) -> str:
    try:
        value = str(UUID(raw))
    except ValueError:
        raise web.HTTPNotFound() from None
    if raw != value:
        raise web.HTTPNotFound()
    return value


def valid_jpeg(content: bytes) -> bool:
    if not 0 < len(content) <= MAX_BYTES:
        return False
    try:
        with Image.open(io.BytesIO(content)) as image:
            if (image.format != "JPEG" or image.width > MAX_EDGE or image.height > MAX_EDGE
                    or image.width < 1 or image.height < 1):
                return False
            image.load()
        return True
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return False


def write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".upload-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def build_app(root: Path, token: str) -> web.Application:
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("ECZ_UPLOAD_TOKEN: требуется отдельный случайный ключ")
    root.mkdir(parents=True, exist_ok=True)
    expected = ("Bearer " + token).encode("ascii")
    app = web.Application(client_max_size=MAX_BYTES + 1)

    def authorized(request: web.Request) -> None:
        received = request.headers.get("Authorization", "").encode("utf-8")
        if not hmac.compare_digest(received, expected):
            raise web.HTTPUnauthorized(headers={"Cache-Control": "no-store"})

    def target(request: web.Request) -> Path:
        item = canonical_id(request.match_info["item_id"])
        digest = request.match_info["digest"]
        if not DIGEST.fullmatch(digest):
            raise web.HTTPNotFound()
        return root / item / f"{digest}.jpg"

    async def get_photo(request):
        path = target(request)
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            raise web.HTTPNotFound(headers={"Cache-Control": "no-store"}) from None
        return web.Response(body=content, content_type="image/jpeg", headers={
            "Cache-Control": "public, max-age=86400, immutable",
            "X-Content-Type-Options": "nosniff",
        })

    async def put_photo(request):
        authorized(request)
        path = target(request)
        if request.content_type != "image/jpeg":
            raise web.HTTPUnsupportedMediaType()
        content = await request.read()
        if not valid_jpeg(content):
            raise web.HTTPBadRequest(text="Expected a JPEG up to 160x160 and 64 KiB")
        # После завершения чтения тела никакого await до замены и уборки старых версий.
        # Одна копия этого сервиса на одном томе; GET никогда не увидит частичный JPEG.
        write_atomic(path, content)
        for previous in path.parent.glob("*.jpg"):
            if previous != path and DIGEST.fullmatch(previous.stem):
                previous.unlink(missing_ok=True)
        return web.Response(status=204, headers=REPLY)

    async def delete_photo(request):
        authorized(request)
        directory = root / canonical_id(request.match_info["item_id"])
        for previous in directory.glob("*.jpg"):
            if DIGEST.fullmatch(previous.stem):
                previous.unlink(missing_ok=True)
        return web.Response(status=204, headers=REPLY)

    async def health(request):
        return web.Response(status=204, headers=REPLY)

    app.router.add_get("/health", health)
    app.router.add_get("/{item_id}/{digest}.jpg", get_photo)
    app.router.add_put("/{item_id}/{digest}.jpg", put_photo)
    app.router.add_delete("/{item_id}", delete_photo)
    return app


if __name__ == "__main__":
    web.run_app(build_app(Path("/data"), os.environ.get("ECZ_UPLOAD_TOKEN", "")),
                host="0.0.0.0", port=8080, access_log=None, print=None)
