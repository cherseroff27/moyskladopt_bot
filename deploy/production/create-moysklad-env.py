"""Create the ignored production MoySklad token file once with hidden input."""
from __future__ import annotations

import getpass
import os
from pathlib import Path
import sys
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.production_moysklad import MoyskladCheckError, validate_token

FILENAME = ".env.production.moysklad"


def write_env(path, token):
    path = Path(path)
    if path.name != FILENAME:
        raise MoyskladCheckError("Допустим только .env.production.moysklad")
    token = validate_token(token)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as output:
        output.write(f"ECZ_MOYSKLAD_TOKEN={token}\n")


def main():
    path = Path(FILENAME)
    if path.exists() or path.is_symlink():
        print("ОШИБКА: .env.production.moysklad уже существует; не перезаписываем", file=sys.stderr)
        return 1
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        print("ОШИБКА: требуется интерактивный терминал", file=sys.stderr)
        return 1
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Токен МойСклад (скрытый ввод): ").strip()
        write_env(path, token)
    except (MoyskladCheckError, OSError, getpass.GetPassWarning, EOFError, KeyboardInterrupt) as exc:
        print(f"ОШИБКА: файл не создан / проверьте настройки ({type(exc).__name__})", file=sys.stderr)
        return 1
    print("OK: создан .env.production.moysklad; токен не отображается")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
