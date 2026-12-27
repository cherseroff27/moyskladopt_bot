"""Локальный интерфейс C2 на 127.0.0.1. Инструкции запуска предоставляются в чате."""
import argparse
import asyncio
import secrets
from urllib.parse import quote


async def main():
    from aiohttp import web
    from sqlalchemy import text
    from app.core.config import settings
    from app.db.database import engine
    from app.db.safety import assert_test_database, TEST_DB_NAME
    from app.db.schema_audit import inspect_schema
    from app.services.product_classification_service import require_classification_admin
    from app.web.classification_auth import Sessions
    from app.web.classification_app import build_app

    assert_test_database(engine)
    async with engine.connect() as conn:
        if await conn.scalar(text('SELECT current_database()')) != TEST_DB_NAME:
            raise RuntimeError('Подключение не к тестовой БД')
        if not (await conn.run_sync(inspect_schema))['ok']:
            raise RuntimeError('Сначала проверьте схему и миграции')
    actor = args.actor
    require_classification_admin(actor)
    sessions = Sessions()
    sessions.local_ticket = secrets.token_urlsafe(32)
    app = build_app(sessions=sessions, token=settings.bot_token)
    app['local_actor'] = actor
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host='127.0.0.1', port=args.port)
    await site.start()
    print(f'[WEB] Локальный вход: http://127.0.0.1:{args.port}/dev-login?ticket={quote(sessions.local_ticket)}', flush=True)
    print('[WEB] Ссылка одноразовая, сервер доступен только на этом компьютере. Остановка: Ctrl+C.', flush=True)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--actor', type=int, required=True)
    parser.add_argument('--port', type=int, default=8765)
    args = parser.parse_args()
    from run_schema_audit import select_test_database
    select_test_database()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
