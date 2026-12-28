"""Общий кабинет ЕЦЗ и HTTP API ручной классификации."""
from dataclasses import asdict
from pathlib import Path
import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
from urllib.parse import parse_qsl, urlsplit

from aiohttp import web

from app.core.security import is_admin
from app.db.database import async_session_factory
from app.services import product_classification_service as service
from app.services import production_image_reader
from app.web.classification_auth import Sessions, verify_init_data, verify_login_widget
from app.web.supply_requests_api import install_supply_routes
from app.web.registrations_api import install_registration_routes
from app.services.system_status_service import system_snapshot

ASSETS = Path(__file__).parent
WIDGET_STATE_COOKIE = "__Host-ecz-login-state"


def build_app(*, sessions: Sessions | None = None, token: str | None = None,
              public_origin: str | None = None, widget_username: str | None = None,
              external_reads_enabled: bool = True, client_actions_enabled: bool = True,
              production_images: bool = False) -> web.Application:
    """public_origin задаётся сервером, а не берётся из заголовков прокси."""
    sessions = sessions or Sessions()
    if public_origin is not None:
        parsed = urlsplit(public_origin)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.port not in (None, 443) or parsed.path not in ('', '/')
                or parsed.query or parsed.fragment or not re.fullmatch(r'[a-zA-Z0-9.-]+', parsed.hostname)
                or '.' not in parsed.hostname or parsed.hostname.endswith('.localhost')):
            raise ValueError('Для админки требуется внешний HTTPS origin')
        public_origin = f'https://{parsed.netloc.lower()}'
        if not token:
            raise ValueError('Для публичной админки требуется токен бота')
    if widget_username is not None and (not public_origin or not re.fullmatch(r'[A-Za-z0-9_]{5,32}', widget_username)):
        raise ValueError('Для Telegram Login Widget нужны HTTPS origin и имя бота')

    csp = ("default-src 'self'; script-src 'self' https://telegram.org; "
           "style-src 'self'; connect-src 'self' https://oauth.telegram.org; "
           "frame-src https://oauth.telegram.org; img-src 'self' data:; "
           "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")

    @web.middleware
    async def errors(request, handler):
        try:
            if public_origin:
                configured_host = urlsplit(public_origin).hostname
                if request.host.lower() not in {configured_host, configured_host + ':443'}:
                    raise PermissionError('Неверный адрес кабинета')
            response = await handler(request)
        except service.ClassificationConflict as exc:
            response = web.json_response({'error': str(exc), 'conflict': True}, status=409)
        except PermissionError as exc:
            response = web.json_response({'error': str(exc)}, status=403)
        except (ValueError, json.JSONDecodeError) as exc:
            response = web.json_response({'error': str(exc)}, status=400)

        except web.HTTPException as exc:
            if not public_origin:
                raise
            response = exc
        except Exception as exc:
            if not public_origin:
                raise
            logging.getLogger(__name__).warning('Ошибка публичного HTTP API (%s)', type(exc).__name__)
            response = web.json_response({'error': 'Внутренняя ошибка сервера'}, status=500)

        response.headers.setdefault('Cache-Control', 'no-store')
        response.headers.setdefault('Referrer-Policy', 'no-referrer')
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        if public_origin:
            response.headers.setdefault('X-Frame-Options', 'DENY')
            response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
            response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000')
        return response

    app = web.Application(middlewares=[errors], client_max_size=16 * 1024)

    def actor(request):
        return sessions.get(request.cookies.get('ecz_classify'))

    def require_admin(request):
        identity = actor(request)
        if not is_admin(identity):
            raise PermissionError('Раздел доступен только администратору')
        return identity

    def same_origin(request):
        expected = public_origin or f'{request.scheme}://{request.host}'
        if request.headers.get('Origin') != expected:
            raise PermissionError('Неверный источник запроса')

    def profile(identity):
        admin = is_admin(identity)
        return {'actor': identity, 'role': 'administrator' if admin else 'classifier', 'can_reset': admin}

    def cookie(response, session, request):
        response.set_cookie('ecz_classify', session, max_age=8 * 3600,
                            httponly=True, secure=bool(public_origin) or request.secure, samesite='Strict', path='/')
        return response

    def html_asset(name, *, classification=False):
        # Старый браузерный кеш JS/CSS не должен переживать обновление приложения.
        # Версия вычисляется по содержимому, без ручной правки HTML при каждом релизе.
        html = (ASSETS / name).read_text(encoding='utf-8')
        assets = [f'{Path(name).stem}.{suffix}' for suffix in ('css', 'js')]
        if name == 'admin.html':
            assets.extend(('admin_supply.js', 'admin_registration.js', 'admin_system.js',
                           'experience.css', 'experience.js', 'vendor-gsap-3.13.0.min.js',
                           'vendor-animate-4.1.1.min.css', 'vendor-lucide-icons.js'))
            if classification:
                html = html.replace('<!-- CLASSIFICATION_SECTION -->', (ASSETS / 'classification.html').read_text(encoding='utf-8'))
                html = html.replace('<!-- CLASSIFICATION_ASSETS -->',
                                    '<link rel="stylesheet" href="/classification.css">\n'
                                    '<script src="/classification.js" defer></script>')
                assets.extend(('classification.css', 'classification.js'))
        for asset in assets:
            version = hashlib.sha256((ASSETS / asset).read_bytes()).hexdigest()[:16]
            html = html.replace(f'"/{asset}"', f'"/{asset}?v={version}"')
        return web.Response(text=html, content_type='text/html', headers={
            'Cache-Control': 'no-store', 'Content-Security-Policy': csp,
        })

    async def page(request):
        return html_asset('admin.html')

    async def supply_page(request):
        try:
            require_admin(request)
        except PermissionError:
            return web.HTTPFound('/')
        return html_asset('admin.html')

    async def registration_page(request):
        try:
            require_admin(request)
        except PermissionError:
            return web.HTTPFound('/')
        return html_asset('admin.html')

    async def system_page(request):
        try:
            require_admin(request)
        except PermissionError:
            return web.HTTPFound('/')
        return html_asset('admin.html')

    async def system_data(request):
        identity = require_admin(request)
        result = await system_snapshot(identity, local=public_origin is None)
        if production_images:
            result["production_images"] = await asyncio.to_thread(production_image_reader.status_snapshot)
        return web.json_response(result)

    async def system_js(request):
        return web.FileResponse(ASSETS / 'admin_system.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def registration_js(request):
        return web.FileResponse(ASSETS / 'admin_registration.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def admin_supply_js(request):
        return web.FileResponse(ASSETS / 'admin_supply.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def classification_page(request):
        try:
            actor(request)
        except PermissionError:
            return web.HTTPFound('/')
        return html_asset('admin.html', classification=True)

    async def admin_js(request):
        return web.FileResponse(ASSETS / 'admin.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def admin_css(request):
        return web.FileResponse(ASSETS / 'admin.css', headers={'Content-Type': 'text/css; charset=utf-8'})

    # Только фиксированный список публичных UI-файлов; нет произвольной раздачи файлов.
    experience_assets = {
        'experience.css': 'text/css',
        'experience.js': 'text/javascript',
        'vendor-gsap-3.13.0.min.js': 'text/javascript',
        'vendor-animate-4.1.1.min.css': 'text/css',
        'vendor-lucide-icons.js': 'text/javascript',
    }

    def experience_asset_handler(filename, content_type):
        async def handler(request):
            return web.FileResponse(ASSETS / filename, headers={'Content-Type': content_type + '; charset=utf-8'})
        return handler

    async def login_config(request):
        return web.json_response({'telegram': bool(token), 'widget_username': widget_username,
                                  'local': public_origin is None})

    async def js(request):
        return web.FileResponse(ASSETS / 'classification.js', headers={'Content-Type': 'text/javascript; charset=utf-8'})

    async def css(request):
        return web.FileResponse(ASSETS / 'classification.css', headers={'Content-Type': 'text/css; charset=utf-8'})

    async def local_login(request):
        # Одноразовый тикет существует только при запуске на loopback и не принимает ID из запроса.
        candidate = request.query.get('ticket', '')
        if public_origin or not sessions.local_ticket or not candidate or request.remote not in {'127.0.0.1', '::1'}:
            raise PermissionError('Локальный вход недоступен')
        import hmac
        if not hmac.compare_digest(candidate.encode(), sessions.local_ticket.encode()):
            raise PermissionError('Неверная ссылка входа')
        sessions.local_ticket = None
        return cookie(web.HTTPFound('/'), sessions.issue(app['local_actor']), request)

    async def telegram_login(request):
        same_origin(request)
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError('Некорректный запрос')
        raw = data.get('init_data')
        user = verify_init_data(raw, token or '')
        # Reordered/encoded copies of the same signed Mini App payload use the
        # same proof. Do not retain the raw user fields or signed query string.
        proof = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))['hash']
        session = sessions.issue(user, init_proof=proof)
        sessions.revoke(request.cookies.get('ecz_classify'))
        return cookie(web.json_response(profile(user)), session, request)

    async def widget_login(request):
        same_origin(request)
        if not widget_username:
            raise PermissionError('Вход через виджет не настроен')
        data = await request.json()
        user = verify_login_widget(data, token or '')
        session = sessions.issue(user, widget_proof=data['hash'])
        sessions.revoke(request.cookies.get('ecz_classify'))
        return cookie(web.json_response(profile(user)), session, request)

    async def start_widget_login(request):
        same_origin(request)
        if not (public_origin and widget_username):
            raise PermissionError('Вход через виджет не настроен')
        # A host-only HTTPS cookie binds the return URL to this browser.
        # No Telegram credentials or user data are stored in the URL state.
        state = secrets.token_urlsafe(32)
        response = web.json_response({'auth_url': f'{public_origin}/auth/telegram/{state}'})
        response.set_cookie(WIDGET_STATE_COOKIE, state, max_age=300, path='/',
                            httponly=True, secure=True, samesite='Lax')
        return response

    async def widget_redirect(request):
        if not (public_origin and widget_username):
            raise PermissionError('Вход через виджет не настроен')
        # Telegram returns signed GET parameters. A random state in the path
        # avoids ambiguity when the provider adds its query string.
        state = request.match_info['state']
        saved = request.cookies.get(WIDGET_STATE_COOKIE, '')
        try:
            if (not re.fullmatch(r'[A-Za-z0-9_-]{43}', state)
                    or not re.fullmatch(r'[A-Za-z0-9_-]{43}', saved)
                    or not hmac.compare_digest(state, saved)):
                raise PermissionError('Неверное состояние входа')
            if len(request.query) != len(set(request.query.keys())):
                raise PermissionError('Недопустимые данные Telegram')
            data = dict(request.query)
            for key in ('id', 'auth_date'):
                value = data.get(key, '')
                if not re.fullmatch(r'[1-9][0-9]{0,18}', value):
                    raise PermissionError('Недопустимые данные Telegram')
                data[key] = int(value)
            user = verify_login_widget(data, token or '')
            session = sessions.issue(user, widget_proof=data['hash'])
            sessions.revoke(request.cookies.get('ecz_classify'))
            response = cookie(web.HTTPSeeOther('/'), session, request)
        except PermissionError:
            # Remove signed data from the location bar, including failures.
            # Do not log request URLs or expose their parameters to the UI.
            response = web.HTTPSeeOther('/?login_error=1')
        response.set_cookie(WIDGET_STATE_COOKIE, '', path='/', max_age=0,
                            expires='Thu, 01 Jan 1970 00:00:00 GMT',
                            httponly=True, secure=True, samesite='Lax')
        return response

    async def logout(request):
        same_origin(request)
        sessions.revoke(request.cookies.get('ecz_classify'))
        response = web.json_response({'ok': True})
        response.set_cookie('ecz_classify', '', path='/', max_age=0,
                            expires='Thu, 01 Jan 1970 00:00:00 GMT',
                            secure=bool(public_origin) or request.secure, httponly=True, samesite='Strict')
        return response

    async def me(request):
        identity = actor(request)
        return web.json_response(profile(identity))

    async def businesses(request):
        identity = actor(request)
        async with async_session_factory() as session:
            return web.json_response(await service.list_business_types(session, identity))

    async def classification_summary(request):
        identity = actor(request)
        async with async_session_factory() as session:
            return web.json_response(await service.classification_summary(session, identity))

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
        result = asdict(row)
        if production_images and row.in_catalog and row.is_working and not row.archived:
            result["photo_gallery"] = await asyncio.to_thread(production_image_reader.gallery_info, row.item_id)
        return web.json_response(result, dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def history(request):
        identity = actor(request)
        async with async_session_factory() as session:
            rows = await service.classification_history(session, identity, request.match_info['item_id'])
            return web.json_response(rows, dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def photo(request):
        identity = actor(request)
        async with async_session_factory() as session:
            item = await service.get_classification(session, identity, request.match_info['item_id'])
        if not (item.in_catalog and item.is_working and not item.archived):
            raise ValueError('Товар недоступен')
        digest = request.match_info.get("digest")
        if production_images:
            image = await asyncio.to_thread(production_image_reader.read_original, item.item_id, digest)
            if image is None:
                raise web.HTTPNotFound()
            return web.Response(body=image.content, content_type=image.content_type,
                                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        if digest is not None:
            raise web.HTTPNotFound()
        from app.integrations.moysklad.product_images import get_product_image
        from app.integrations.product_image_store import known_empty, read_image, save_image
        image = read_image(item.item_id)
        if image is None and external_reads_enabled and not known_empty(item.item_id):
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
        same_origin(request)
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {'status', 'version', 'business_codes', 'note'}:
            raise ValueError('Некорректная форма товара')
        async with async_session_factory() as session, session.begin():
            result = await service.set_classification(session, identity, request.match_info['item_id'],
                status=payload['status'], expected_version=payload['version'],
                business_codes=payload['business_codes'], note=payload['note'])
        return web.json_response(asdict(result), dumps=lambda value: json.dumps(value, default=str, ensure_ascii=False))

    async def batch_save(request):
        identity = actor(request)
        same_origin(request)
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {'items', 'action', 'business_codes'}:
            raise ValueError('Некорректная форма групповой разметки')
        async with async_session_factory() as session, session.begin():
            result = await service.batch_classify(session, identity, **payload)
        return web.json_response(result)

    async def reset_preview(request):
        identity = actor(request)
        async with async_session_factory() as session:
            return web.json_response(await service.reset_preview(session, identity))

    async def reset_all(request):
        identity = actor(request)
        service.require_global_reset_admin(identity)
        same_origin(request)
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {'confirmation', 'expected_changed'} or payload['confirmation'] != 'СБРОСИТЬ ВСЁ':
            raise ValueError('Для сброса требуется подтверждение')
        async with async_session_factory() as session, session.begin():
            result = await service.reset_all_classifications(session, identity,
                                                               expected_changed=payload['expected_changed'])
        return web.json_response(result)

    async def send_supply_notification(telegram_id, message):
        from aiogram import Bot
        async with Bot(token=token) as bot:
            await asyncio.wait_for(bot.send_message(telegram_id, message, parse_mode='HTML'), timeout=10)

    # Одноразовый локальный вход не получает токена и не отправляет сообщения.
    install_supply_routes(app, require_admin=require_admin, same_origin=same_origin,
                          transitions_enabled=client_actions_enabled,
                          notify=send_supply_notification if public_origin and token and client_actions_enabled else None)
    async def send_registration_notification(client_id, status):
        from aiogram import Bot
        from app.services.registration_notification_service import notify_registration_result
        async with Bot(token=token) as bot:
            return await asyncio.wait_for(notify_registration_result(bot, client_id, status), timeout=12)

    install_registration_routes(app, require_admin=require_admin, same_origin=same_origin,
                                external_reads_enabled=external_reads_enabled,
                                decisions_enabled=client_actions_enabled,
                                notify=send_registration_notification if public_origin and token and client_actions_enabled else None)

    async def close_moysklad(_app):
        from app.integrations.moysklad.client import close_moysklad_http_client
        await close_moysklad_http_client()

    app.on_cleanup.append(close_moysklad)

    async def health(_request):
        # Liveness only. No user/DB/runtime details and no repeated external calls.
        return web.Response(status=204)

    app.router.add_get('/health', health)
    app.router.add_get('/', page)
    app.router.add_get('/registrations', registration_page)
    app.router.add_get('/system', system_page)
    app.router.add_get('/api/system/status', system_data)
    app.router.add_get('/admin_system.js', system_js)
    app.router.add_get('/admin_registration.js', registration_js)
    app.router.add_get('/supply-requests', supply_page)
    app.router.add_get('/admin_supply.js', admin_supply_js)
    app.router.add_get('/classification', classification_page)
    app.router.add_get('/admin.js', admin_js)
    app.router.add_get('/admin.css', admin_css)
    for filename, content_type in experience_assets.items():
        app.router.add_get('/' + filename, experience_asset_handler(filename, content_type))
    app.router.add_get('/api/login-config', login_config)
    app.router.add_post('/api/login-widget', widget_login)
    app.router.add_post('/api/login-widget/start', start_widget_login)
    app.router.add_get('/auth/telegram/{state}', widget_redirect)
    app.router.add_post('/api/logout', logout)
    app.router.add_get('/classification.js', js)
    app.router.add_get('/classification.css', css)
    app.router.add_get('/dev-login', local_login)
    app.router.add_post('/api/login', telegram_login)
    app.router.add_get('/api/me', me)
    app.router.add_get('/api/businesses', businesses)
    app.router.add_get('/api/classification/summary', classification_summary)
    app.router.add_get('/api/queue', queue)
    app.router.add_get('/api/items/{item_id}', item)
    app.router.add_get('/api/items/{item_id}/history', history)
    app.router.add_get('/api/items/{item_id}/photo', photo)
    app.router.add_get('/api/items/{item_id}/photos/{digest}', photo)
    app.router.add_post('/api/items/{item_id}', save)
    app.router.add_post('/api/classification/batch', batch_save)
    app.router.add_get('/api/reset-preview', reset_preview)
    app.router.add_post('/api/reset-all', reset_all)
    return app
