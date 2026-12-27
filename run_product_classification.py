"""Административная проверка C1 в локальной тестовой БД. МойСклад: только GET."""
import argparse
import asyncio
from dataclasses import asdict
import json


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument('--actor', type=int, help='Telegram ID администратора; при единственном ADMIN_TELEGRAM_IDS выбирается автоматически')
    commands = root.add_subparsers(dest='command', required=True)
    commands.add_parser('businesses')
    sync = commands.add_parser('sync')
    sync.add_argument('--apply', action='store_true', help='Записать полный снимок каталога в тестовую БД')
    queue = commands.add_parser('queue')
    queue.add_argument('--status', choices=['new', 'classified', 'none', 'deferred', 'all'], default='new')
    queue.add_argument('--query')
    queue.add_argument('--limit', type=int, default=20)
    queue.add_argument('--offset', type=int, default=0)
    for name in ['show', 'history', 'set']:
        command = commands.add_parser(name)
        command.add_argument('item_id')
        if name == 'set':
            command.add_argument('--status', required=True, choices=['new', 'classified', 'none', 'deferred'])
            command.add_argument('--version', required=True, type=int)
            command.add_argument('--business', action='append', default=[])
            command.add_argument('--note')
            command.add_argument('--apply', action='store_true', help='Сохранить правку; без флага проверка с откатом')
    return root


async def run(args):
    from sqlalchemy import text
    from app.core.config import settings
    from app.db.database import engine, async_session_factory
    from app.db.safety import assert_test_database, TEST_DB_NAME
    from app.db.schema_audit import inspect_schema
    from app.services import product_classification_service as service
    from app.integrations.moysklad.classification_catalog import fetch_classification_catalog

    assert_test_database(engine)
    try:
        actor = args.actor
        if actor is None:
            if len(settings.admin_ids) != 1:
                raise ValueError('Укажите --actor со своим ID из ADMIN_TELEGRAM_IDS')
            actor = next(iter(settings.admin_ids))
        service.require_classification_admin(actor)
        async with engine.connect() as connection:
            if await connection.scalar(text('SELECT current_database()')) != TEST_DB_NAME:
                raise RuntimeError('Сервер подтвердил другую БД')
            report = await connection.run_sync(inspect_schema)
            if not report['ok']:
                raise RuntimeError('Сначала примените миграции: run_schema_migrations.py --apply --backup ...')
        products = await fetch_classification_catalog() if args.command == 'sync' else None
        async with async_session_factory() as session, session.begin():
            if args.command == 'sync':
                count = await service.import_catalog(session, actor, products)
                result = dict(imported=count, eligible=sum(not p.archived and service.normalize_product(p)['is_working'] for p in products),
                              applied=args.apply)
            elif args.command == 'businesses':
                result = await service.list_business_types(session, actor)
            elif args.command == 'queue':
                result = [asdict(item) for item in await service.list_classifications(
                    session, actor, status=None if args.status == 'all' else args.status,
                    query=args.query, limit=args.limit, offset=args.offset)]
            elif args.command == 'show':
                result = asdict(await service.get_classification(session, actor, args.item_id))
            elif args.command == 'history':
                result = await service.classification_history(session, actor, args.item_id)
            else:
                result = dict(applied=args.apply, item=asdict(await service.set_classification(
                    session, actor, args.item_id, status=args.status, expected_version=args.version,
                    business_codes=args.business, note=args.note)))
            if args.command in {'sync', 'set'} and not args.apply:
                await session.rollback()
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    finally:
        await engine.dispose()


def main(argv=None):
    args = parser().parse_args(argv)
    from run_schema_audit import select_test_database
    select_test_database()
    try:
        return asyncio.run(run(args))
    except (ValueError, PermissionError, RuntimeError) as exc:
        print(f'[CLASSIFY] {exc}')
        return 2
    except Exception as exc:
        # URL хранилища, токены и тело внешнего ответа не выводим.
        response = getattr(exc, 'response', None)
        print(f'[CLASSIFY] {type(exc).__name__}; HTTP={getattr(response, "status_code", None)}')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
