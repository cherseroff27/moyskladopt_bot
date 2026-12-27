"""Изолированный HTTP-сервис миниатюр для обратного HTTPS-прокси (loopback:8766)."""
import asyncio
import hashlib
import re
from uuid import UUID

from aiohttp import web
from app.integrations.product_image_store import read_image, image_digest
from app.integrations.product_thumbnails import thumbnail_base, resize_thumbnail
from app.core.config import settings


def build_app() -> web.Application:
    app = web.Application()
    slots = asyncio.Semaphore(4)

    async def photo(request):
        try:
            item_id = str(UUID(request.match_info['item_id']))
        except ValueError:
            raise web.HTTPNotFound() from None
        digest = request.match_info['digest']
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or image_digest(item_id) != digest:
            raise web.HTTPNotFound()
        async with slots:
            try:
                image = await asyncio.to_thread(read_image, item_id)
                if image is None or hashlib.sha256(image.content).hexdigest() != digest:
                    raise web.HTTPNotFound()
                content = await asyncio.to_thread(resize_thumbnail, image.content)
            except (OSError, ValueError):
                raise web.HTTPNotFound() from None
        return web.Response(body=content, content_type="image/jpeg", headers={
            "Cache-Control": "public, max-age=86400, immutable",
            "X-Content-Type-Options": "nosniff",
        })

    app.router.add_get('/{item_id}/{digest}.jpg', photo)
    return app


if __name__ == '__main__':
    if not thumbnail_base(settings.product_thumbnail_base_url):
        raise SystemExit("[THUMBNAILS] Укажите действительный PRODUCT_THUMBNAIL_BASE_URL (HTTPS)")
    try:
        import PIL  # Optional until public media is configured.
    except ImportError:
        raise SystemExit('[THUMBNAILS] Установите зависимости из requirements-thumbnails.txt') from None
    web.run_app(build_app(), host='127.0.0.1', port=8766, access_log=None)
