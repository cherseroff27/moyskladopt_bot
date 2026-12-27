"""HTTP API и статика интерфейса C2; доступ к БД только через проверенного сотрудника."""
from dataclasses import asdict
from pathlib import Path
import json

from aiohttp import web

from app.core.config import settings
from app.core.security import is_admin
from app.db.database import async_session_factory
from app.services import product_classification_service as service
from app.web.classification_auth import Sessions, verify_init_data

ASSETS = Path(__file__).parent


def build_app(*, sessions: Sessions | None = None, token: str | None = None) -> web.Application:
    sessions = sessions or Sessions()

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except service.ClassificationConflict as exc:
            return web.json_response({'error': str(exc), 'conflict': True}, status=409)
        except PermissionError as exc:
            return web.json_response({'error': str(exc)}, status=403)
        except (ValueError, json.JSONDecodeError) as exc:
            return web.json_response({'error': str(exc)}, status=400)

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024)

    def actor(request):
        return sessions.get(request.cookies.get('ecz_classify'))

    def cookie(response, session, request):
        response.set_cookie('ecz_classify', session, max_age=8 * 3600,
                            httponly=True, secure=request.secure, samesite='Strict', path='/')
        return response

    async def page(request):
        return web.FileResponse(ASSETS / 'classification.html', headers={'Cache-Control': 'no-store',
                                                                           'Content-Security-Policy': "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"})

    async def js(request):
        return web.FileResponse(ASSETS / 'classification.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def css(request):
        return web.FileResponse(ASSETS / 'classification.css', headers={'Content-Type': 'text/css; charset=utf-8'})

    async def local_login(request):
        # Одноразовый тикет существует только при запуске на loopback и не принимает ID из запроса.
        candidate = request.query.get('ticket', '')
        if not sessions.local_ticket or not candidate or request.remote not in {'127.0.0.1', '::1'}:
            raise PermissionError('Локальный вход недоступен')
        import hmac
        if not hmac.compare_digest(candidate, sessions.local_ticket):
            raise PermissionError('Неверная ссылка входа')
        sessions.local_ticket = None
        return cookie(web.HTTPFound('/'), sessions.issue(app['local_actor']), request)

    async def telegram_login(request):
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError('Некорректный запрос')
        user = verify_init_data(data.get('init_data'), token or '')
        return cookie(web.json_response({'actor': user}), sessions.issue(user), request)

    async def me(request):
        identity = actor(request)
        return web.json_response({'actor': identity, 'can_reset': is_admin(identity)})

    async def businesses(request):
        identity = actor(request)
        async with async_session_factory() as session:
            return web.json_response(await service.list_business_types(session, identity))

    async def queue(request):
        identity = actor(request)
        params = request.query
        async with async_session_factory() as session:
            rows = await service.list_classifications(session, identity, status=None if params.get('status') == 'all' else params.get('status', 'new'),
                query=params.get('q') or None, limit=int(params.get('limit', '20')), offset=int(params.get('offset', '0')))
            return web.json_response([asdict(row) for row in rows], dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def item(request):
        identity = actor(request)
        async with async_session_factory() as session:
            row = await service.get_classification(session, identity, request.match_info['item_id'])
            return web.json_response(asdict(row), dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def history(request):
        identity = actor(request)
        async with async_session_factory() as session:
            rows = await service.classification_history(session, identity, request.match_info['item_id'])
            return web.json_response(rows, dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def photo(request):
        identity = actor(request)
        from app.integrations.moysklad.product_images import get_product_image
        from app.integrations.product_image_store import known_empty, read_image, save_image
        async with async_session_factory() as session:
            item = await service.get_classification(session, identity, request.match_info['item_id'])
        if not (item.in_catalog and item.is_working and not item.archived):
            raise ValueError('Товар недоступен')
        image = read_image(item.item_id)
        if image is None and not known_empty(item.item_id):
            image = await get_product_image(item.item_id)
            if image is not None:
                try:
                    save_image(item.item_id, image)
                except (OSError, ValueError):
                    pass  # Фото уже получено; сбой локального кеша не скрывает товар.
        if image is None:
            raise web.HTTPNotFound()
        return web.Response(body=image.content, content_type='image/png' if image.filename.endswith('.png') else 'image/jpeg',
                            headers={'Cache-Control': 'private, max-age=300', 'X-Content-Type-Options': 'nosniff'})

    async def save(request):
        identity = actor(request)
        origin = request.headers.get('Origin')
        if origin != f'{request.scheme}://{request.host}':
            raise PermissionError('Неверный источник запроса')
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {'status', 'version', 'business_codes', 'note'}:
            raise ValueError('Некорректная форма товара')
        async with async_session_factory() as session, session.begin():
            result = await service.set_classification(session, identity, request.match_info['item_id'],
                status=payload['status'], expected_version=payload['version'],
                business_codes=payload['business_codes'], note=payload['note'])
        return web.json_response(asdict(result), dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def reset_preview(request):
        identity = actor(request)
        async with async_session_factory() as session:
            return web.json_response(await service.reset_preview(session, identity))

    async def reset_all(request):
        identity = actor(request)
        service.require_global_reset_admin(identity)
        if request.headers.get('Origin') != f'{request.scheme}://{request.host}':
            raise PermissionError('Неверный источник запроса')
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {'confirmation', 'expected_changed'} or payload['confirmation'] != 'СБРОСИТЬ ВСЁ':
            raise ValueError('Для сброса требуется подтверждение')
        async with async_session_factory() as session, session.begin():
            result = await service.reset_all_classifications(session, identity,
                                                               expected_changed=payload['expected_changed'])
        return web.json_response(result)

    app.router.add_get('/', page)
    app.router.add_get('/classification.js', js)
    app.router.add_get('/classification.css', css)
    app.router.add_get('/dev-login', local_login)
    app.router.add_post('/api/login', telegram_login)
    app.router.add_get('/api/me', me)
    app.router.add_get('/api/businesses', businesses)
    app.router.add_get('/api/queue', queue)
    app.router.add_get('/api/items/{item_id}', item)
    app.router.add_get('/api/items/{item_id}/history', history)
    app.router.add_get('/api/items/{item_id}/photo', photo)
    app.router.add_post('/api/items/{item_id}', save)
    app.router.add_get('/api/reset-preview', reset_preview)
    app.router.add_post('/api/reset-all', reset_all)
    return app
