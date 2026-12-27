"""Проверить копию восстановлением в одноразовую БД того же Docker PostgreSQL."""
import argparse
from pathlib import Path
import subprocess
from uuid import uuid4

from dotenv import dotenv_values
from run_local_services import child_environment

ROOT = Path(__file__).resolve().parent


def docker(args: list[str], *, stdin=None, timeout: int = 180) -> str:
    result = subprocess.run(['docker', 'compose', 'exec', '-T', 'postgres', *args],
                            cwd=ROOT, env=child_environment(), stdin=stdin,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f'Восстановление: {args[0]} завершился с кодом {result.returncode}')
    return result.stdout.decode('utf-8', errors='replace').strip()


def verify(path: Path) -> None:
    if not path.is_file():
        raise FileNotFoundError(path)
    with path.open('rb') as stream:
        if stream.read(5) != b'PGDMP':
            raise ValueError('Ожидался архив PostgreSQL в custom-формате')
    user = dotenv_values(ROOT / '.env').get('DB_USER')
    if not user:
        raise RuntimeError('В .env отсутствует DB_USER')
    name = 'ecz_restore_check_' + uuid4().hex[:16]
    created = False
    try:
        docker(['createdb', '-U', user, name])
        created = True
        with path.open('rb') as stream:
            docker(['pg_restore', '-U', user, '--no-owner', '--no-acl', '-d', name],
                   stdin=stream, timeout=600)
        revision = docker(['psql', '-U', user, '-d', name, '-At', '-c',
                           'SELECT version_num FROM alembic_version']).strip()
        from app.db.schema_audit import alembic_config
        from alembic.script import ScriptDirectory
        head = ScriptDirectory.from_config(alembic_config()).get_current_head()
        if revision != head:
            raise RuntimeError('Восстановленная копия содержит другую ревизию Alembic')
        print(f'[RESTORE] Проверено в одноразовой БД: Alembic {head}', flush=True)
    finally:
        if created:
            docker(['dropdb', '-U', user, '--force', name])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    args = parser.parse_args(argv)
    verify(args.archive)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
