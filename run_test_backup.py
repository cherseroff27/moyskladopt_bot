"""Отдельная резервная копия локальной тестовой PostgreSQL без миграции схемы."""
import argparse
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--verify', action='store_true', help='Восстановить копию в одноразовую БД и удалить её')
    parser.add_argument('--pg-dump', help='Путь к pg_dump; по умолчанию Docker Compose postgres')
    args = parser.parse_args(argv)
    from run_schema_audit import audit, select_test_database
    select_test_database()
    import asyncio
    from run_schema_migrations import create_backup
    report = asyncio.run(audit())
    if not report['ok']:
        raise RuntimeError('Схема тестовой БД не совпадает с моделями; копия не создавалась')
    checksum = create_backup(args.output, pg_dump=args.pg_dump)
    print(f'[BACKUP] {args.output.resolve()}; SHA-256 {checksum}', flush=True)
    if args.verify:
        from run_verify_test_backup import verify
        verify(args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
